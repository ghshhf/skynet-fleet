// 孩子模式的远程通道：手机主动出站连 /pair 中继，不开任何入站端口。
//
// 协议对齐 tools/cloudnode/wsrelay.py 的 /pair：
//   1. WS 握手后第一条文本帧 {"room":"<id>","token":"<hmac>"}
//      hmac = HMAC_SHA256(secret, room) 的 hex 前 32 位
//   2. 回 {"ok":true,"waiting":true} 或 {"ok":true,"paired":true}
//   3. 之后双向透传：每行一条桥指令，与 127.0.0.1:8765 的行协议完全一致
//   4. 20 秒 WS Ping 保活，防 PaaS 空闲超时掐连接
//
// 零第三方库：纯 Java 11 + javax.net.ssl，编译后只增加几 KB dex。
package app.fleet.bridge;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Log;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import javax.net.ssl.SSLParameters;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;
import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.SecureRandom;
import java.util.Base64;

final class BridgePairLink {

    static final String PREFS = "fleet_bridge_cfg";
    static final String K_URL = "relay_url";
    static final String K_ROOM = "room";
    static final String K_SECRET = "secret";

    private final Context ctx;
    private final BridgeKeepAliveService host;
    private volatile boolean alive = true;
    private static volatile Thread loopThread;
    private static final Object TX_LOCK = new Object();
    private static volatile OutputStream ACTIVE_OUT;
    private static volatile boolean ACTIVE_PAIRED;

    /** 手机侧主动事件推送（通知、状态变化等），经已配对的 /pair 长连接发 EV 行。 */
    static void pushEvent(String line) {
        OutputStream out = ACTIVE_OUT;
        if (!ACTIVE_PAIRED || out == null) return;
        try {
            synchronized (TX_LOCK) {
                if (ACTIVE_OUT != out) return;
                frame(out, 1, ("EV " + line).getBytes(StandardCharsets.UTF_8), true);
                out.flush();
            }
        } catch (Exception ignored) {
        }
    }

    BridgePairLink(Context ctx, BridgeKeepAliveService host) {
        this.ctx = ctx;
        this.host = host;
    }

    void stop() {
        alive = false;
    }

    static void save(Context ctx, String url, String room, String secret) {
        SharedPreferences p = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        p.edit().putString(K_URL, url).putString(K_ROOM, room)
                .putString(K_SECRET, secret).apply();
        Log.i("fleet-bridge", "pair cfg saved url=" + url + " room=" + room
                + " secret_len=" + secret.length());
        // 配置更新立即唤醒重连，不等最长 30 秒退避（否则会错过中继的配对窗口）
        Thread t = loopThread;
        if (t != null) t.interrupt();
    }

    void start() {
        Thread t = new Thread(this::loop, "fleet-bridge-pair");
        t.setDaemon(true);
        loopThread = t;
        t.start();
    }

    private void loop() {
        long backoff = 2000L;
        while (alive) {
            SharedPreferences p = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            String url = p.getString(K_URL, "");
            String room = p.getString(K_ROOM, "");
            String secret = p.getString(K_SECRET, "");
            if (url.isEmpty() || room.isEmpty() || secret.isEmpty()) {
                try { Thread.sleep(5000L); } catch (InterruptedException ignored) { }
                continue;
            }
            try {
                serve(url.trim(), room.trim(), secret);
                backoff = 2000L;                 // 配对成功过，断线后快速重连
            } catch (Exception e) {
                Log.e("fleet-bridge", "pair link error url=" + url + " room=" + room, e);
            }
            if (!alive) break;
            try { Thread.sleep(backoff); } catch (InterruptedException ignored) { }
            // 被配置更新唤醒时从快速档重连，不沿用旧退避
            backoff = Math.min(backoff * 2, 30000L);
        }
    }

    private static String pairToken(String room, String secret) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
        byte[] digest = mac.doFinal(room.getBytes(StandardCharsets.UTF_8));
        StringBuilder sb = new StringBuilder(64);
        for (byte b : digest) sb.append(String.format("%02x", b & 0xff));
        return sb.substring(0, 32);
    }

    private void serve(String url, String room, String secret) throws Exception {
        URI u = URI.create(url);
        String scheme = (u.getScheme() == null ? "wss" : u.getScheme()).toLowerCase();
        boolean tls = scheme.equals("wss");
        String rawHost = u.getHost();
        // IPv6 字面量在 URI 里带方括号，InetSocketAddress/SNIHostName 都不接受方括号
        String peerHost = (rawHost != null && rawHost.startsWith("[") && rawHost.endsWith("]"))
                ? rawHost.substring(1, rawHost.length() - 1) : rawHost;
        if (peerHost == null || peerHost.isEmpty()) throw new IllegalArgumentException("bad relay host");
        boolean ipLiteral = peerHost.indexOf(':') >= 0
                || peerHost.matches("\\d{1,3}(\\.\\d{1,3}){3}");
        String hostHeader = (peerHost.indexOf(':') >= 0 ? "[" + peerHost + "]" : peerHost);
        int port = u.getPort() > 0 ? u.getPort() : (tls ? 443 : 80);
        String path = u.getRawPath();
        if (path == null || path.isEmpty() || path.equals("/")) path = "/pair";
        if (u.getRawQuery() != null && !u.getRawQuery().isEmpty()) path += "?" + u.getRawQuery();

        Socket raw = new Socket();
        raw.connect(new InetSocketAddress(peerHost, port), 8000);
        // 不设读超时：空闲时靠下面的 20 秒 WS Ping 保活，
        // 设 25 秒读超时会在 PaaS 尚无响应时先把自己掐断。
        Socket sock = raw;
        if (tls) {
            SSLSocket ssl = (SSLSocket) ((SSLSocketFactory) SSLSocketFactory.getDefault())
                    .createSocket(raw, peerHost, port, true);
            SSLParameters sp = ssl.getSSLParameters();
            // RFC 6066 禁止把 IP 字面量放进 SNI；IPv6 直连时只做证书主机名校验
            if (!ipLiteral) {
                sp.setServerNames(java.util.Collections.singletonList(new javax.net.ssl.SNIHostName(peerHost)));
            }
            sp.setEndpointIdentificationAlgorithm("HTTPS");
            ssl.setSSLParameters(sp);
            ssl.startHandshake();
            sock = ssl;
        }
        try (Socket s = sock;
             InputStream in = new BufferedInputStream(s.getInputStream());
             OutputStream out = new BufferedOutputStream(s.getOutputStream())) {

            byte[] nonce = new byte[16];
            new SecureRandom().nextBytes(nonce);
            String key = Base64.getEncoder().encodeToString(nonce);
            String req = "GET " + path + " HTTP/1.1\r\n"
                    + "Host: " + hostHeader + (port == (tls ? 443 : 80) ? "" : ":" + port) + "\r\n"
                    + "Upgrade: websocket\r\n"
                    + "Connection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + key + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\n\r\n";
            synchronized (TX_LOCK) {
                out.write(req.getBytes(StandardCharsets.US_ASCII));
                out.flush();
            }

            ByteArrayOutputStream head = new ByteArrayOutputStream();
            int b;
            while ((b = in.read()) != -1) {
                head.write(b);
                if (head.size() > 8192) throw new IllegalStateException("ws handshake too long");
                byte[] arr = head.toByteArray();
                int n = arr.length;
                if (n >= 4 && arr[n - 4] == '\r' && arr[n - 3] == '\n'
                        && arr[n - 2] == '\r' && arr[n - 1] == '\n') break;
            }
            String hs = new String(head.toByteArray(), StandardCharsets.ISO_8859_1);
            if (!hs.startsWith("HTTP/1.1 101")) throw new IllegalStateException("ws handshake: " + hs.split("\r\n")[0]);

            String hello = "{\"room\":\"" + esc(room) + "\",\"token\":\""
                    + pairToken(room, secret) + "\"}";
            synchronized (TX_LOCK) {
                frame(out, 1, hello.getBytes(StandardCharsets.UTF_8), true);
                out.flush();   // 必须立刻冲出去：BufferedOutputStream 不 flush，中继永远等不到第一帧
            }

            boolean paired = false;
            boolean authed = false;
            long lastPing = System.currentTimeMillis();
            try {
            while (alive) {
                if (System.currentTimeMillis() - lastPing >= 20000L) {
                    synchronized (TX_LOCK) {
                        frame(out, 9, "hb".getBytes(StandardCharsets.US_ASCII), true);
                        out.flush();
                    }
                    lastPing = System.currentTimeMillis();
                }
                int b0 = in.read();
                if (b0 < 0) throw new IllegalStateException("ws closed");
                int b1 = in.read();
                if (b1 < 0) throw new IllegalStateException("ws closed");
                // RFC 6455：第 1 字节 bit7 是 FIN，第 2 字节 bit7 才是 MASK
                boolean masked = (b1 & 0x80) != 0;
                int opcode = b0 & 0x0f;
                int len = b1 & 0x7f;
                if (len == 126) len = ((in.read() & 0xff) << 8) | (in.read() & 0xff);
                else if (len == 127) {
                    long l = 0;
                    for (int i = 0; i < 8; i++) l = (l << 8) | (in.read() & 0xff);
                    if (l > 1 << 20) throw new IllegalStateException("ws frame too big");
                    len = (int) l;
                }
                byte[] mask = masked ? new byte[4] : null;
                if (masked) readFully(in, mask);
                byte[] payload = new byte[len];
                readFully(in, payload);
                if (masked) for (int i = 0; i < len; i++) payload[i] ^= mask[i & 3];

                if (opcode == 8) break;                              // close
                if (opcode == 9) {
                    synchronized (TX_LOCK) {
                        frame(out, 10, payload, true);
                        out.flush();
                    }
                    continue;
                }
                if (opcode == 10) { lastPing = System.currentTimeMillis(); continue; }
                if (opcode != 1 && opcode != 2) continue;

                String text = new String(payload, StandardCharsets.UTF_8);
                Log.i("fleet-bridge", "pair recv op=" + opcode + " paired=" + paired
                        + " len=" + text.length() + " head=" + text.substring(0, Math.min(90, text.length())));
                if (!paired) {
                    if (text.contains("\"paired\":true")) {
                        paired = true;
                        ACTIVE_OUT = out;
                        ACTIVE_PAIRED = true;
                        Log.i("fleet-bridge", "pair linked room=" + room);
                    } else if (text.contains("\"ok\":false")) {
                        throw new IllegalStateException("pair refused: " + text);
                    }
                    continue;
                }
                // 行协议：与本机 127.0.0.1:8765 一致，第一行必须 AUTH <TOKEN>
                for (String line : text.split("\r?\n")) {
                    String cmd = line.trim();
                    if (cmd.isEmpty()) continue;
                    String reply;
                    if (!authed) {
                        if (cmd.startsWith("AUTH ") && BridgeKeepAliveService.TOKEN.equals(cmd.substring(5).trim())) {
                            authed = true;
                            reply = "OK auth";
                        } else {
                            reply = "ERR auth";
                        }
                    } else {
                        Log.i("fleet-bridge", "pair dispatch " + cmd);
                        reply = host.dispatchRemote(cmd);
                        Log.i("fleet-bridge", "pair reply " + cmd + " len="
                                + (reply == null ? -1 : reply.length()));
                    }
                    if (reply != null) {
                        synchronized (TX_LOCK) {
                            frame(out, 1, reply.getBytes(StandardCharsets.UTF_8), true);
                            out.flush();
                        }
                        Log.i("fleet-bridge", "pair sent " + cmd);
                    }
                }
            }
            } finally {
                synchronized (TX_LOCK) {
                    if (ACTIVE_OUT == out) { ACTIVE_PAIRED = false; ACTIVE_OUT = null; }
                }
            }
        }
    }

    private static void readFully(InputStream in, byte[] buf) throws Exception {
        int off = 0;
        while (off < buf.length) {
            int n = in.read(buf, off, buf.length - off);
            if (n < 0) throw new IllegalStateException("ws truncated");
            off += n;
        }
    }

    private static void frame(OutputStream out, int opcode, byte[] data, boolean mask) throws Exception {
        int n = data.length;
        out.write(0x80 | opcode);
        if (n < 126) out.write((mask ? 0x80 : 0) | n);
        else if (n < 65536) {
            out.write((mask ? 0x80 : 0) | 126);
            out.write((n >>> 8) & 0xff);
            out.write(n & 0xff);
        } else {
            out.write((mask ? 0x80 : 0) | 127);
            for (int i = 7; i >= 0; i--) out.write((int) ((n >>> (i * 8)) & 0xff));
        }
        if (mask) {
            byte[] k = new byte[4];
            new SecureRandom().nextBytes(k);
            out.write(k);
            for (int i = 0; i < n; i++) out.write(data[i] ^ k[i & 3]);
        } else {
            out.write(data);
        }
    }

    private static String esc(String s) {
        return s.replace("\\", "\\\\").replace("\"", "\\\"");
    }
}
