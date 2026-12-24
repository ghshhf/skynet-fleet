// 常驻壳兼控制端口：进程活着的这一层，和"能不能注入"彻底分开。
//
// 为什么端口开在这里，而不是无障碍服务里（2026-11-01 改）：
//   原先两件事挤在一个服务上，「端口通不通」同时意味着「进程活没活」和
//   「无障碍开没开」。可它们坏起来完全不是一回事：
//     · 进程被回收   → 端口消失，但 `settings get secure enabled_accessibility_services`
//                      里还写着「已启用」，电脑侧读到 enabled=True 就判定「本来就在」，
//                      然后连不上端口，报出来是「桥被系统杀了，或 adb forward 没建」——
//                      三件事挤一句话里，等于没说。
//     · 无障碍被关闭 → 进程还在、端口还在，但 dispatchGesture 什么都点不动。
//   分开之后每种故障都能被单独认出来：
//     端口连不上      = 进程没了（该拉活）
//     端口通但 ERR no-a11y = 进程在，无障碍没开（该去设置里点一下）
//     动作正常        = 真能用
//
// 为什么必须有前台服务（不是可选优化）：
//   HyperOS 回收这个进程之后，没有任何 adb 通路能把它拉回来——
//   写 secure settings 重开会直接拒（WRITE_SECURE_SETTINGS 被拒），
//   startservice 也拒（要 BIND_ACCESSIBILITY_SERVICE）。
//   前台服务 + START_STICKY 是唯一一条"不用人手"的路：
//   进程被杀了系统会把服务重建回来，重建后端口自己就回来了。
//
// 孩子模式（2026-12-24 升级）：仍不开任何入站端口，另加一条主动出站 WSS 连 /pair
// 的远程通道（BridgePairLink），让「有流量即可看」成立；不读通知、不持 wake lock。
// 锁屏态三条只读指令（BATT / LOCK / LOC）在这一层直接答，不依赖无障碍。
package app.fleet.bridge;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.location.Location;
import android.location.LocationManager;
import android.os.BatteryManager;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.provider.Settings;
import android.app.KeyguardManager;
import android.util.Log;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class BridgeKeepAliveService extends Service {

    static final String TOKEN = "__TOKEN__";
    private static final int PORT = 8765;

    private static final String CHANNEL_ID = "fleet-bridge-alive";
    private static final int NOTIF_ID = 0x4654;          // 'F''T'

    private final ExecutorService pool = Executors.newCachedThreadPool();
    private volatile boolean running = true;
    private volatile ServerSocket server;
    private BridgePairLink pairLink;

    /**
     * 把进程抬成前台。任何入口（无障碍服务连上、权限页被拉起）都可以调，幂等。
     *
     * 一定要 try/catch：Android 12+ 的「后台启动前台服务」限制会抛
     * ForegroundServiceStartNotAllowedException。真被拦了也不该把桥带崩 ——
     * 掉回普通 startService，服务照样活，只是优先级少一层，比直接挂掉强。
     */
    public static void ensure(Context ctx) {
        if (ctx == null) return;
        Intent i = new Intent(ctx, BridgeKeepAliveService.class);
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                ctx.startForegroundService(i);
            } else {
                ctx.startService(i);
            }
        } catch (Exception e) {
            try {
                ctx.startService(i);
            } catch (Exception ignored) {
            }
        }
    }

    @Override
    public void onCreate() {
        super.onCreate();
        channel(this);
        foreground();
        listen();
        pairLink = new BridgePairLink(this, this);
        pairLink.start();
    }

    /** 前台化必须成功，否则 startForegroundService 会在 5 秒后以 FGS 超时杀进程。 */
    private void foreground() {
        Notification n;
        try {
            n = build(this);
        } catch (Exception e) {
            Log.e("fleet-bridge", "build notification failed", e);
            return;
        }
        if (Build.VERSION.SDK_INT >= 34) {
            // specialUse 无 24 小时配额；getLastKnownLocation 是按需读缓存，
            // 不需要 LOCATION 前台服务类型（那会在定位未授时直接抛 SecurityException）。
            try {
                startForeground(NOTIF_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE);
                return;
            } catch (Exception e) {
                Log.e("fleet-bridge", "startForeground SPECIAL_USE failed", e);
            }
        }
        try {
            startForeground(NOTIF_ID, n);
        } catch (Exception e) {
            Log.e("fleet-bridge", "startForeground plain failed", e);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        // 兜底：无论从哪条路径 startForegroundService 进来，都要确保前台化已执行。
        foreground();
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        if (pairLink != null) pairLink.stop();
        try {
            if (server != null) server.close();
        } catch (Exception ignored) {
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    // ------------------------------------------------------------ 控制通道

    private void listen() {
        if (server != null) return;                      // 已经在听了，别重开（会 Address already in use）
        Thread t = new Thread(() -> {
            try {
                server = new ServerSocket(PORT, 8, InetAddress.getByName("127.0.0.1"));
                while (running) {
                    Socket s = server.accept();
                    pool.execute(() -> handle(s));
                }
            } catch (Exception e) {
                // 端口被占或服务被停：静默退出，不打扰用户
            }
        }, "fleet-bridge-accept");
        t.setDaemon(true);
        t.start();
    }

    private void handle(Socket sock) {
        try (Socket s = sock;
             BufferedReader in = new BufferedReader(new InputStreamReader(s.getInputStream(), "UTF-8"));
             PrintWriter out = new PrintWriter(new OutputStreamWriter(s.getOutputStream(), "UTF-8"), true)) {
            boolean authed = false;
            String line;
            while ((line = in.readLine()) != null) {
                line = line.trim();
                if (line.isEmpty()) continue;
                if (!authed) {
                    if (line.startsWith("AUTH ") && TOKEN.equals(line.substring(5).trim())) {
                        authed = true;
                        out.println("OK auth");
                    } else {
                        out.println("ERR auth");
                    }
                    continue;
                }
                out.println(answer(line));
            }
        } catch (Exception ignored) {
        }
    }

    /** 远程 /pair 通道复用同一套行协议；AUTH 由 BridgePairLink 在连接层先过。 */
    String dispatchRemote(String line) {
        return answer(line);
    }

    private String answer(String line) {
        String up = line.toUpperCase();
        // PING 问「进程活着吗」，A11Y 问「能不能点」，两件事分开。
        if (up.equals("PING")) return "PONG";
        if (up.equals("A11Y") || up.equals("STATE")) {
            return BridgeService.ready()
                    ? "OK a11y ready"
                    : "ERR no-a11y 无障碍服务未连接";
        }
        // 锁屏态三条只读：走前台服务，与无障碍是否可用无关。
        if (up.equals("BATT")) return battery();
        if (up.equals("LOCK")) return lockState();
        if (up.equals("LOC")) return location();
        // 只读数据采集层：不依赖无障碍，锁屏态也能读。
        String data = BridgeData.dispatch(this, line);
        if (data != null) return data;
        // 其余指令要注入能力，住在无障碍服务里。
        return BridgeService.dispatch(line);
    }

    private String battery() {
        BatteryManager bm = (BatteryManager) getSystemService(BATTERY_SERVICE);
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        int level = bm == null ? -1 : bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY);
        boolean charging = bm != null && bm.isCharging();
        boolean save = pm != null && pm.isPowerSaveMode();
        boolean white = false;
        try {
            white = pm != null && pm.isIgnoringBatteryOptimizations(getPackageName());
        } catch (Exception ignored) {
        }
        return "OK batt level=" + level + " charging=" + (charging ? 1 : 0)
                + " powersave=" + (save ? 1 : 0) + " whitelist=" + (white ? 1 : 0);
    }

    private String lockState() {
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        KeyguardManager km = (KeyguardManager) getSystemService(KEYGUARD_SERVICE);
        boolean interactive = pm == null || pm.isInteractive();
        boolean locked = km != null && km.isKeyguardLocked();
        return "OK lock screen=" + (interactive ? "on" : "off")
                + " keyguard=" + (locked ? "locked" : "unlocked");
    }

    private String location() {
        if (checkSelfPermission(android.Manifest.permission.ACCESS_FINE_LOCATION)
                != PackageManager.PERMISSION_GRANTED
                && checkSelfPermission(android.Manifest.permission.ACCESS_COARSE_LOCATION)
                != PackageManager.PERMISSION_GRANTED) {
            return "ERR no-location-perm 定位权限未授予";
        }
        LocationManager lm = (LocationManager) getSystemService(LOCATION_SERVICE);
        if (lm == null) return "ERR no-location-service";
        Location best = null;
        for (String p : new String[]{LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER,
                LocationManager.FUSED_PROVIDER}) {
            try {
                Location l = lm.getLastKnownLocation(p);
                if (l != null && (best == null || l.getTime() > best.getTime())) best = l;
            } catch (Exception ignored) {
            }
        }
        if (best == null) return "ERR no-location-fix 暂无缓存定位";
        return "OK loc lat=" + best.getLatitude() + " lon=" + best.getLongitude()
                + " acc=" + best.getAccuracy() + " ts=" + best.getTime();
    }

    // ------------------------------------------------------------ 通知

    private static void channel(Context ctx) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        NotificationManager nm = (NotificationManager) ctx.getSystemService(NOTIFICATION_SERVICE);
        if (nm == null) return;
        if (nm.getNotificationChannel(CHANNEL_ID) != null) return;
        NotificationChannel c = new NotificationChannel(
                CHANNEL_ID, "编队桥", NotificationManager.IMPORTANCE_LOW);
        c.setDescription("辅助功能常驻状态提示");
        c.setShowBadge(false);
        c.enableVibration(false);
        c.setSound(null, null);
        nm.createNotificationChannel(c);
    }

    private static Notification build(Context ctx) {
        // 点通知直接跳到无障碍设置：桥真被关了，人第一眼就能在这里重开
        Intent go = new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS);
        go.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT;
        if (Build.VERSION.SDK_INT >= 23) flags |= PendingIntent.FLAG_IMMUTABLE;
        PendingIntent pi = PendingIntent.getActivity(ctx, 0, go, flags);

        Notification.Builder b = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(ctx, CHANNEL_ID)
                : new Notification.Builder(ctx);
        b.setSmallIcon(android.R.drawable.ic_menu_compass)
                .setContentTitle("辅助服务运行中")
                .setContentText("服务正常")
                .setOngoing(true)
                .setShowWhen(false)
                .setContentIntent(pi);
        return b.build();
    }
}
