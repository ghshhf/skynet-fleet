// 编队桥：只读数据采集层（无需无障碍，锁屏态也能读）。
// 每条指令返回单行 JSON 文本，沿用桥既有一行一回执的行协议。
// 数据源全部是 Android 公开 ContentProvider / MediaStore / 系统服务，
// 权限由 Manifest 声明并由控制端在授权后逐项核验，未授权如实报 ERR。
package app.fleet.bridge;

import android.accounts.Account;
import android.accounts.AccountManager;
import android.accessibilityservice.AccessibilityServiceInfo;
import android.app.usage.UsageStats;
import android.app.usage.UsageStatsManager;
import android.content.ClipData;
import android.app.admin.DevicePolicyManager;
import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.net.ConnectivityManager;
import android.net.NetworkInfo;
import android.net.Uri;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Environment;
import android.provider.CallLog;
import android.provider.ContactsContract;
import android.provider.MediaStore;
import android.provider.Settings;
import android.telephony.TelephonyManager;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import java.io.File;
import java.text.SimpleDateFormat;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Date;
import java.util.Deque;
import java.util.List;
import java.util.Locale;

public final class BridgeData {

    private static final int DEFAULT_LIMIT = 20;
    private static final int MAX_LIMIT = 200;
    private static final Deque<String> NOTIFS = new ArrayDeque<>();
    private static final SimpleDateFormat TS = new SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.CHINA);

    private BridgeData() {}

    public static void addNotification(String pkg, String text) {
        if (text == null || text.trim().isEmpty()) return;
        String row = jstr(pkg) + ":" + jstr(text.trim());
        synchronized (NOTIFS) {
            NOTIFS.addLast(row);
            while (NOTIFS.size() > 80) NOTIFS.removeFirst();
        }
    }

    /** 返回 null 表示不是本层指令，交给无障碍执行层。 */
    public static String dispatch(Context ctx, String line) {
        String[] parts = line.split("\\s+", 2);
        String op = parts[0].toUpperCase();
        String rest = parts.length > 1 ? parts[1].trim() : "";
        try {
            switch (op) {
                case "DEVICE":    return device(ctx);
                case "PERMS":     return perms(ctx);
                case "SMS":       return sms(ctx, rest);
                case "CALLS":     return calls(ctx, rest);
                case "CONTACTS":  return contacts(ctx, rest);
                case "PHOTOS":    return media(ctx, MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
                        new String[]{MediaStore.Images.Media._ID, MediaStore.Images.Media.DISPLAY_NAME,
                                MediaStore.Images.Media.RELATIVE_PATH, MediaStore.Images.Media.DATE_TAKEN,
                                MediaStore.Images.Media.SIZE, MediaStore.Images.Media.WIDTH,
                                MediaStore.Images.Media.HEIGHT, MediaStore.Images.Media.LATITUDE,
                                MediaStore.Images.Media.LONGITUDE, MediaStore.Images.Media.BUCKET_DISPLAY_NAME},
                        MediaStore.Images.Media.DATE_TAKEN, "photos", rest);
                case "VIDEOS":    return media(ctx, MediaStore.Video.Media.EXTERNAL_CONTENT_URI,
                        new String[]{MediaStore.Video.Media._ID, MediaStore.Video.Media.DISPLAY_NAME,
                                MediaStore.Video.Media.RELATIVE_PATH, MediaStore.Video.Media.DATE_TAKEN,
                                MediaStore.Video.Media.SIZE, MediaStore.Video.Media.DURATION,
                                MediaStore.Video.Media.WIDTH, MediaStore.Video.Media.HEIGHT},
                        MediaStore.Video.Media.DATE_TAKEN, "videos", rest);
                case "AUDIO":     return media(ctx, MediaStore.Audio.Media.EXTERNAL_CONTENT_URI,
                        new String[]{MediaStore.Audio.Media._ID, MediaStore.Audio.Media.DISPLAY_NAME,
                                MediaStore.Audio.Media.RELATIVE_PATH, MediaStore.Audio.Media.DATE_ADDED,
                                MediaStore.Audio.Media.SIZE, MediaStore.Audio.Media.DURATION,
                                MediaStore.Audio.Media.ARTIST, MediaStore.Audio.Media.TITLE},
                        MediaStore.Audio.Media.DATE_ADDED, "audio", rest);
                case "FILES":     return files(rest);
                case "APPS":      return apps(ctx, rest);
                case "CALENDAR":  return calendar(ctx, rest);
                case "WIFI":      return wifi(ctx);
                case "NET":       return net(ctx);
                case "CLIP":      return clip(ctx);
                case "ACCOUNTS":  return accounts(ctx);
                case "USAGE":     return usage(ctx, rest);
                case "NOTIFS":    return notifs(rest);
                case "WINDOWS":   return windows();
                case "UITEXT":    return uiText(rest);
                default:          return null;
            }
        } catch (SecurityException e) {
            return "ERR no-permission " + e.getMessage();
        } catch (Exception e) {
            return "ERR " + e.getClass().getSimpleName() + ": " + e.getMessage();
        }
    }

    private static int limit(String rest) {
        if (rest == null || rest.trim().isEmpty()) return DEFAULT_LIMIT;
        try { return Math.max(1, Math.min(Integer.parseInt(rest.trim().split("\\s+")[0]), MAX_LIMIT)); }
        catch (NumberFormatException e) { return DEFAULT_LIMIT; }
    }

    // ------------------------------------------------------------ 基础状态

    private static String device(Context ctx) {
        StringBuilder sb = new StringBuilder("OK device {");
        sb.append("\"manufacturer\":").append(jstr(Build.MANUFACTURER)).append(',');
        sb.append("\"model\":").append(jstr(Build.MODEL)).append(',');
        sb.append("\"brand\":").append(jstr(Build.BRAND)).append(',');
        sb.append("\"release\":").append(jstr(Build.VERSION.RELEASE)).append(',');
        sb.append("\"sdk\":").append(Build.VERSION.SDK_INT).append(',');
        sb.append("\"display\":").append(jstr(Build.DISPLAY)).append(',');
        sb.append("\"android_id\":").append(jstr(safeGet(ctx, Settings.Secure.ANDROID_ID))).append(',');
        sb.append("\"serial\":").append(jstr(safeGet(ctx, "serial"))).append(',');
        try {
            TelephonyManager tm = (TelephonyManager) ctx.getSystemService(Context.TELEPHONY_SERVICE);
            sb.append("\"line1\":").append(jstr(tm == null ? "" : tm.getLine1Number())).append(',');
            sb.append("\"sim_operator\":").append(jstr(tm == null ? "" : tm.getSimOperatorName())).append(',');
            sb.append("\"network_operator\":").append(jstr(tm == null ? "" : tm.getNetworkOperatorName())).append(',');
            sb.append("\"sim_state\":").append(tm == null ? -1 : tm.getSimState()).append(',');
        } catch (Exception ignored) { }
        sb.append("\"screen\":").append(jstr(ctx.getResources().getDisplayMetrics().widthPixels
                + "x" + ctx.getResources().getDisplayMetrics().heightPixels));
        return sb.append('}').toString();
    }

    private static String safeGet(Context ctx, String key) {
        try { return Settings.Secure.getString(ctx.getContentResolver(), key); }
        catch (Exception e) { return ""; }
    }

    private static String perms(Context ctx) {
        String[] all = {
                "READ_SMS", "READ_CALL_LOG", "READ_CONTACTS",
                "READ_MEDIA_IMAGES", "READ_MEDIA_VIDEO", "READ_MEDIA_AUDIO", "READ_EXTERNAL_STORAGE",
                "READ_CALENDAR", "GET_ACCOUNTS", "ACCESS_WIFI_STATE", "ACCESS_NETWORK_STATE",
                "READ_PHONE_STATE", "QUERY_ALL_PACKAGES", "PACKAGE_USAGE_STATS", "MANAGE_EXTERNAL_STORAGE",
                "ACCESS_FINE_LOCATION", "ACCESS_BACKGROUND_LOCATION", "BLUETOOTH_SCAN", "POST_NOTIFICATIONS"
        };
        StringBuilder sb = new StringBuilder("OK perms {");
        for (int i = 0; i < all.length; i++) {
            if (i > 0) sb.append(',');
            String p = "android.permission." + all[i];
            sb.append(jstr(all[i])).append(':')
                    .append(ctx.checkSelfPermission(p) == PackageManager.PERMISSION_GRANTED ? 1 : 0);
        }
        sb.append(",\"usage_appops\":").append(opMode(ctx, "GET_USAGE_STATS"));
        sb.append(",\"storage_appops\":").append(opMode(ctx, "MANAGE_EXTERNAL_STORAGE"));
        return sb.append('}').toString();
    }

    private static int opMode(Context ctx, String op) {
        try {
            return ((android.app.AppOpsManager) ctx.getSystemService(Context.APP_OPS_SERVICE))
                    .checkOpNoThrow(op, android.os.Process.myUid(), ctx.getPackageName());
        } catch (Exception e) { return -1; }
    }

    // ------------------------------------------------------------ 通信数据

    private static String sms(Context ctx, String rest) {
        require(ctx, "android.permission.READ_SMS");
        int n = limit(rest);
        StringBuilder sb = new StringBuilder("OK sms [");
        Cursor c = ctx.getContentResolver().query(Uri.parse("content://sms"),
                new String[]{"_id", "address", "date", "type", "body", "thread_id"},
                null, null, "date DESC");
        if (c != null) {
            try {
                boolean first = true;
                for (int i = 0; i < n && c.moveToNext(); i++) {
                    if (!first) sb.append(',');
                    first = false;
                    sb.append("{\"id\":").append(c.getLong(0))
                            .append(",\"addr\":").append(jstr(c.getString(1)))
                            .append(",\"ts\":").append(c.getLong(2))
                            .append(",\"type\":").append(c.getInt(3))
                            .append(",\"body\":").append(jstr(c.getString(4)))
                            .append(",\"thread\":").append(c.getLong(5)).append('}');
                }
            } finally { c.close(); }
        }
        return sb.append(']').toString();
    }

    private static String calls(Context ctx, String rest) {
        require(ctx, "android.permission.READ_CALL_LOG");
        int n = limit(rest);
        StringBuilder sb = new StringBuilder("OK calls [");
        Cursor c = ctx.getContentResolver().query(CallLog.Calls.CONTENT_URI,
                new String[]{CallLog.Calls._ID, CallLog.Calls.NUMBER, CallLog.Calls.DATE,
                        CallLog.Calls.DURATION, CallLog.Calls.TYPE, CallLog.Calls.CACHED_NAME},
                null, null, CallLog.Calls.DATE + " DESC");
        if (c != null) {
            try {
                boolean first = true;
                for (int i = 0; i < n && c.moveToNext(); i++) {
                    if (!first) sb.append(',');
                    first = false;
                    sb.append("{\"id\":").append(c.getLong(0))
                            .append(",\"num\":").append(jstr(c.getString(1)))
                            .append(",\"ts\":").append(c.getLong(2))
                            .append(",\"dur\":").append(c.getLong(3))
                            .append(",\"type\":").append(c.getInt(4))
                            .append(",\"name\":").append(jstr(c.getString(5))).append('}');
                }
            } finally { c.close(); }
        }
        return sb.append(']').toString();
    }

    private static String contacts(Context ctx, String rest) {
        require(ctx, "android.permission.READ_CONTACTS");
        int n = limit(rest);
        android.util.LongSparseArray<String> emails = new android.util.LongSparseArray<>();
        Cursor ec = ctx.getContentResolver().query(ContactsContract.CommonDataKinds.Email.CONTENT_URI,
                new String[]{ContactsContract.CommonDataKinds.Email.CONTACT_ID,
                        ContactsContract.CommonDataKinds.Email.DATA}, null, null, null);
        if (ec != null) {
            try {
                while (ec.moveToNext()) {
                    long cid = ec.getLong(0);
                    String e = ec.getString(1);
                    if (e != null && !e.isEmpty()) {
                        String old = emails.get(cid);
                        emails.put(cid, old == null ? e : old + ";" + e);
                    }
                }
            } finally { ec.close(); }
        }
        StringBuilder sb = new StringBuilder("OK contacts [");
        Cursor c = ctx.getContentResolver().query(ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
                new String[]{ContactsContract.CommonDataKinds.Phone.CONTACT_ID,
                        ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME,
                        ContactsContract.CommonDataKinds.Phone.NUMBER,
                        ContactsContract.CommonDataKinds.Phone.TYPE},
                null, null, ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME + " ASC");
        if (c != null) {
            try {
                boolean first = true;
                for (int i = 0; i < n && c.moveToNext(); i++) {
                    if (!first) sb.append(',');
                    first = false;
                    long cid = c.getLong(0);
                    sb.append("{\"cid\":").append(cid)
                            .append(",\"name\":").append(jstr(c.getString(1)))
                            .append(",\"num\":").append(jstr(c.getString(2)))
                            .append(",\"type\":").append(c.getInt(3))
                            .append(",\"email\":").append(jstr(emails.get(cid))).append('}');
                }
            } finally { c.close(); }
        }
        return sb.append(']').toString();
    }

    // ------------------------------------------------------------ 相册 / 媒体

    private static String media(Context ctx, Uri uri, String[] cols, String sort, String tag, String rest) {
        requireMedia(ctx);
        int n = limit(rest);
        StringBuilder sb = new StringBuilder("OK ").append(tag).append(" [");
        Cursor c = ctx.getContentResolver().query(uri, cols, null, null, sort + " DESC");
        if (c != null) {
            try {
                String[] keys = {"id", "name", "path", "ts", "size", "w", "h", "lat", "lon", "bucket"};
                boolean first = true;
                for (int i = 0; i < n && c.moveToNext(); i++) {
                    if (!first) sb.append(',');
                    first = false;
                    sb.append('{');
                    for (int k = 0; k < cols.length; k++) {
                        if (k > 0) sb.append(',');
                        sb.append(jstr(keys[k])).append(':');
                        int t = c.getType(k);
                        if (t == Cursor.FIELD_TYPE_INTEGER) sb.append(c.getLong(k));
                        else if (t == Cursor.FIELD_TYPE_FLOAT) sb.append(c.getDouble(k));
                        else sb.append(jstr(c.getString(k)));
                    }
                    sb.append('}');
                }
            } finally { c.close(); }
        }
        return sb.append(']').toString();
    }

    private static void requireMedia(Context ctx) {
        if (Build.VERSION.SDK_INT >= 33) {
            boolean any = ctx.checkSelfPermission("android.permission.READ_MEDIA_IMAGES") == PackageManager.PERMISSION_GRANTED
                    || ctx.checkSelfPermission("android.permission.READ_MEDIA_VIDEO") == PackageManager.PERMISSION_GRANTED
                    || ctx.checkSelfPermission("android.permission.READ_MEDIA_AUDIO") == PackageManager.PERMISSION_GRANTED;
            if (!any) throw new SecurityException("READ_MEDIA_*");
        } else {
            require(ctx, "android.permission.READ_EXTERNAL_STORAGE");
        }
    }

    private static String files(String rest) {
        String[] a = rest.trim().split("\\s+");
        String sub = a.length > 0 && !a[0].isEmpty() ? a[0] : "";
        int n = a.length > 1 ? limit(a[1]) : DEFAULT_LIMIT;
        File root = Environment.getExternalStorageDirectory();
        File dir = new File(root, sub);
        if (!dir.exists() || !dir.isDirectory()) return "ERR no-dir " + dir.getAbsolutePath();
        File[] list = dir.listFiles();
        if (list == null) return "ERR no-access " + dir.getAbsolutePath();
        StringBuilder sb = new StringBuilder("OK files {\"dir\":").append(jstr(sub.isEmpty() ? "/" : sub))
                .append(",\"total\":").append(list.length).append(",\"rows\":[");
        java.util.Arrays.sort(list, (x, y) -> Long.compare(y.lastModified(), x.lastModified()));
        for (int i = 0; i < Math.min(n, list.length); i++) {
            if (i > 0) sb.append(',');
            File f = list[i];
            sb.append("{\"name\":").append(jstr(f.getName()))
                    .append(",\"dir\":").append(f.isDirectory() ? 1 : 0)
                    .append(",\"size\":").append(f.isDirectory() ? 0 : f.length())
                    .append(",\"mtime\":").append(jstr(TS.format(new Date(f.lastModified())))).append('}');
        }
        return sb.append("]}").toString();
    }

    // ------------------------------------------------------------ 应用 / 日历 / 账号

    private static String apps(Context ctx, String rest) {
        int n = limit(rest);
        PackageManager pm = ctx.getPackageManager();
        List<PackageInfo> all = pm.getInstalledPackages(0);
        java.util.Collections.sort(all, (x, y) -> Long.compare(y.firstInstallTime, x.firstInstallTime));
        StringBuilder sb = new StringBuilder("OK apps {\"total\":").append(all.size()).append(",\"rows\":[");
        int count = 0;
        for (PackageInfo p : all) {
            if (count >= n) break;
            if (count > 0) sb.append(',');
            count++;
            sb.append("{\"pkg\":").append(jstr(p.packageName))
                    .append(",\"name\":").append(jstr(loadLabel(pm, p)))
                    .append(",\"ver\":").append(jstr(p.versionName))
                    .append(",\"sys\":").append((p.applicationInfo.flags & ApplicationInfo.FLAG_SYSTEM) != 0 ? 1 : 0)
                    .append(",\"install\":").append(p.firstInstallTime)
                    .append(",\"update\":").append(p.lastUpdateTime).append('}');
        }
        return sb.append("]}").toString();
    }

    private static String loadLabel(PackageManager pm, PackageInfo p) {
        try {
            CharSequence c = p.applicationInfo.loadLabel(pm);
            return c == null ? p.packageName : c.toString();
        } catch (Exception e) { return p.packageName; }
    }

    private static String calendar(Context ctx, String rest) {
        require(ctx, "android.permission.READ_CALENDAR");
        int n = limit(rest);
        StringBuilder sb = new StringBuilder("OK calendar [");
        Cursor c = ctx.getContentResolver().query(Uri.parse("content://com.android.calendar/events"),
                new String[]{"_id", "title", "dtstart", "dtend", "eventLocation", "description"},
                null, null, "dtstart DESC");
        if (c != null) {
            try {
                boolean first = true;
                for (int i = 0; i < n && c.moveToNext(); i++) {
                    if (!first) sb.append(',');
                    first = false;
                    sb.append("{\"id\":").append(c.getLong(0))
                            .append(",\"title\":").append(jstr(c.getString(1)))
                            .append(",\"start\":").append(c.getLong(2))
                            .append(",\"end\":").append(c.getLong(3))
                            .append(",\"loc\":").append(jstr(c.getString(4)))
                            .append(",\"desc\":").append(jstr(c.getString(5))).append('}');
                }
            } finally { c.close(); }
        }
        return sb.append(']').toString();
    }

    private static String accounts(Context ctx) {
        require(ctx, "android.permission.GET_ACCOUNTS");
        Account[] list = AccountManager.get(ctx).getAccounts();
        StringBuilder sb = new StringBuilder("OK accounts [");
        for (int i = 0; i < list.length; i++) {
            if (i > 0) sb.append(',');
            sb.append("{\"name\":").append(jstr(list[i].name))
                    .append(",\"type\":").append(jstr(list[i].type)).append('}');
        }
        return sb.append(']').toString();
    }

    private static String usage(Context ctx, String rest) {
        long days = 7;
        try { if (!rest.isEmpty()) days = Math.max(1, Math.min(Long.parseLong(rest.trim()), 90)); }
        catch (NumberFormatException ignored) { }
        long end = System.currentTimeMillis(), start = end - days * 86400000L;
        UsageStatsManager um = (UsageStatsManager) ctx.getSystemService(Context.USAGE_STATS_SERVICE);
        List<UsageStats> list = um == null ? new ArrayList<>() : um.queryUsageStats(UsageStatsManager.INTERVAL_DAILY, start, end);
        java.util.Collections.sort(list, (x, y) -> Long.compare(y.getTotalTimeInForeground(), x.getTotalTimeInForeground()));
        StringBuilder sb = new StringBuilder("OK usage {\"days\":").append(days).append(",\"rows\":[");
        for (int i = 0; i < Math.min(list.size(), 50); i++) {
            if (i > 0) sb.append(',');
            UsageStats u = list.get(i);
            sb.append("{\"pkg\":").append(jstr(u.getPackageName()))
                    .append(",\"ms\":").append(u.getTotalTimeInForeground())
                    .append(",\"last\":").append(u.getLastTimeUsed()).append('}');
        }
        return sb.append("]}").toString();
    }

    // ------------------------------------------------------------ 网络 / 剪贴板

    private static String wifi(Context ctx) {
        require(ctx, "android.permission.ACCESS_WIFI_STATE");
        WifiManager wm = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
        if (wm == null) return "ERR no-wifi";
        WifiInfo info = wm.getConnectionInfo();
        if (info == null) return "OK wifi none";
        int ip = info.getIpAddress();
        String ipStr = String.format(Locale.US, "%d.%d.%d.%d", ip & 0xff, (ip >> 8) & 0xff,
                (ip >> 16) & 0xff, (ip >> 24) & 0xff);
        return "OK wifi {\"ssid\":" + jstr(info.getSSID()) + ",\"bssid\":" + jstr(info.getBSSID())
                + ",\"ip\":" + jstr(ipStr) + ",\"speed\":" + info.getLinkSpeed()
                + ",\"rssi\":" + info.getRssi() + ",\"enabled\":" + (wm.isWifiEnabled() ? 1 : 0) + "}";
    }

    private static String net(Context ctx) {
        require(ctx, "android.permission.ACCESS_NETWORK_STATE");
        ConnectivityManager cm = (ConnectivityManager) ctx.getSystemService(Context.CONNECTIVITY_SERVICE);
        NetworkInfo ni = cm == null ? null : cm.getActiveNetworkInfo();
        return "OK net {\"connected\":" + (ni != null && ni.isConnected() ? 1 : 0)
                + ",\"type\":" + (ni == null ? -1 : ni.getType())
                + ",\"subtype\":" + (ni == null ? -1 : ni.getSubtype())
                + ",\"name\":" + jstr(ni == null ? "" : ni.getTypeName()) + "}";
    }

    private static String clip(Context ctx) {
        android.content.ClipboardManager cm = (android.content.ClipboardManager)
                ctx.getSystemService(Context.CLIPBOARD_SERVICE);
        if (cm == null || !cm.hasPrimaryClip()) return "OK clip none";
        ClipData.Item item = cm.getPrimaryClip().getItemAt(0);
        return "OK clip " + jstr(item == null || item.getText() == null ? "" : item.getText().toString());
    }

    // ------------------------------------------------------------ 无障碍树与通知

    private static String notifs(String rest) {
        int n = limit(rest);
        List<String> all;
        synchronized (NOTIFS) { all = new ArrayList<>(NOTIFS); }
        int from = Math.max(0, all.size() - n);
        StringBuilder sb = new StringBuilder("OK notifs [");
        for (int i = from; i < all.size(); i++) {
            if (i > from) sb.append(',');
            sb.append('{').append(all.get(i)).append('}');
        }
        return sb.append("]").toString();
    }

    private static String windows() {
        BridgeService svc = BridgeService.get();
        if (svc == null) return "ERR no-a11y";
        List<AccessibilityWindowInfo> ws = svc.getWindows();
        if (ws == null) return "OK windows []";
        StringBuilder sb = new StringBuilder("OK windows [");
        for (int i = 0; i < ws.size(); i++) {
            if (i > 0) sb.append(',');
            AccessibilityWindowInfo w = ws.get(i);
            AccessibilityNodeInfo root = w.getRoot();
            sb.append("{\"id\":").append(w.getId())
                    .append(",\"type\":").append(w.getType())
                    .append(",\"layer\":").append(w.getLayer())
                    .append(",\"focused\":").append(w.isFocused() ? 1 : 0)
                    .append(",\"pkg\":").append(jstr(root == null ? "" : String.valueOf(root.getPackageName())));
            if (root != null) root.recycle();
            sb.append('}');
        }
        return sb.append(']').toString();
    }

    private static String uiText(String rest) {
        BridgeService svc = BridgeService.get();
        if (svc == null) return "ERR no-a11y";
        int n = limit(rest);
        List<AccessibilityWindowInfo> ws = svc.getWindows();
        StringBuilder sb = new StringBuilder("OK uitext [");
        int count = 0;
        if (ws != null) {
            for (AccessibilityWindowInfo w : ws) {
                AccessibilityNodeInfo root = w.getRoot();
                if (root == null) continue;
                try { count = walkText(root, sb, count, n); }
                finally { root.recycle(); }
                if (count >= n) break;
            }
        }
        return sb.append(']').toString();
    }

    private static int walkText(AccessibilityNodeInfo node, StringBuilder sb, int count, int n) {
        if (node == null || count >= n) return count;
        CharSequence t = node.getText();
        CharSequence d = node.getContentDescription();
        String s = t == null ? "" : t.toString().trim();
        String ds = d == null ? "" : d.toString().trim();
        if ((!s.isEmpty() || !ds.isEmpty()) && (!s.equals(ds))) {
            if (count > 0) sb.append(',');
            count++;
            sb.append("{\"pkg\":").append(jstr(node.getPackageName() == null ? "" : String.valueOf(node.getPackageName())))
                    .append(",\"cls\":").append(jstr(node.getClassName() == null ? "" : String.valueOf(node.getClassName())))
                    .append(",\"text\":").append(jstr(s))
                    .append(",\"desc\":").append(jstr(ds)).append('}');
        }
        for (int i = 0; i < node.getChildCount() && count < n; i++) {
            AccessibilityNodeInfo c = node.getChild(i);
            if (c != null) {
                try { count = walkText(c, sb, count, n); }
                finally { c.recycle(); }
            }
        }
        return count;
    }

    // ------------------------------------------------------------ 工具

    private static void require(Context ctx, String perm) {
        if (ctx.checkSelfPermission(perm) != PackageManager.PERMISSION_GRANTED)
            throw new SecurityException(perm.replace("android.permission.", ""));
    }

    private static String jstr(String s) {
        if (s == null) return "\"\"";
        StringBuilder sb = new StringBuilder("\"");
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '"') sb.append("\\\"");
            else if (c == '\\') sb.append("\\\\");
            else if (c == '\n') sb.append("\\n");
            else if (c == '\r') sb.append("\\r");
            else if (c == '\t') sb.append("\\t");
            else if (c < 0x20) sb.append(String.format(Locale.US, "\\u%04x", (int) c));
            else sb.append(c);
        }
        return sb.append('"').toString();
    }
}
