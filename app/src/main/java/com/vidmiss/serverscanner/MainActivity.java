package com.vidmiss.serverscanner;

import android.os.Bundle;
import android.webkit.*;
import androidx.appcompat.app.AppCompatActivity;
import android.content.SharedPreferences;
import org.json.JSONArray;
import org.json.JSONObject;

import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Semaphore;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

public class MainActivity extends AppCompatActivity {
    private WebView webView;
    private volatile boolean isScanning = false;
    private SharedPreferences prefs;
    private SharedPreferences foundPrefs;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        prefs = getSharedPreferences("MCScannerPrefs", MODE_PRIVATE);
        foundPrefs = getSharedPreferences("FoundServers", MODE_PRIVATE);

        webView = new WebView(this);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(true);
        settings.setAllowContentAccess(true);

        webView.addJavascriptInterface(new AndroidInterface(), "Android");
        webView.setWebViewClient(new WebViewClient());

        setContentView(webView);
        webView.loadUrl("file:///android_asset/www/index.html");
    }

    private static final int THREADS = 64;
    private static final int CONNECT_TIMEOUT_MS = 800;

    private void js(String code) {
        runOnUiThread(() -> webView.evaluateJavascript(code, null));
    }

    static long ipToLong(String ip) {
        String[] o = ip.trim().split("\\.");
        if (o.length != 4) throw new IllegalArgumentException("not an IPv4 address: " + ip);
        long v = 0;
        for (String part : o) {
            int b = Integer.parseInt(part.trim());
            if (b < 0 || b > 255) throw new IllegalArgumentException("bad octet: " + part);
            v = (v << 8) | b;
        }
        return v;
    }

    static String longToIp(long v) {
        return ((v >> 24) & 255) + "." + ((v >> 16) & 255) + "." + ((v >> 8) & 255) + "." + (v & 255);
    }

    /** JSON is a valid JS literal except for raw U+2028/2029, so escape those. */
    private static String toJsLiteral(JSONObject o) {
        return o.toString().replace("\u2028", "\\u2028").replace("\u2029", "\\u2029");
    }

    /** Stores the server, replacing any earlier entry with the same ip:port. */
    private synchronized void saveServer(JSONObject server) {
        try {
            JSONArray old = new JSONArray(foundPrefs.getString("servers", "[]"));
            JSONArray out = new JSONArray();
            String ip = server.optString("ip");
            for (int i = 0; i < old.length(); i++) {
                JSONObject e = old.optJSONObject(i);
                if (e != null && !ip.equals(e.optString("ip"))) out.put(e);
            }
            out.put(server);
            foundPrefs.edit().putString("servers", out.toString()).apply();
        } catch (Exception ignored) {}
    }

    public class AndroidInterface {
        @JavascriptInterface
        public void startScan(String startIp, int count) {
            if (isScanning) return;

            final long startAddr;
            final int port;
            try {
                String[] parts = startIp.trim().split(":");
                startAddr = ipToLong(parts[0]);
                port = parts.length > 1 ? Integer.parseInt(parts[1].trim()) : 25565;
                if (port < 1 || port > 65535) throw new IllegalArgumentException("bad port");
            } catch (Exception e) {
                js("log(" + JSONObject.quote("Invalid start address: " + startIp + " (use e.g. 1.2.3.4:25565)") + ");");
                js("scanCompleted();");
                return;
            }
            // Never run past 255.255.255.255
            final int total = (int) Math.max(0, Math.min((long) count, 0xFFFFFFFFL - startAddr + 1));

            isScanning = true;
            prefs.edit().putString("lastIp", startIp).apply();
            js("document.getElementById('status').textContent = 'Scanning...';");

            new Thread(() -> {
                ExecutorService pool = Executors.newFixedThreadPool(THREADS);
                Semaphore slots = new Semaphore(THREADS);
                AtomicInteger done = new AtomicInteger();
                AtomicInteger found = new AtomicInteger();
                int dispatched = 0;

                try {
                    for (; dispatched < total && isScanning; dispatched++) {
                        slots.acquire();
                        final String host = longToIp(startAddr + dispatched);
                        js("devLog(" + JSONObject.quote("Checking \u2192 " + host + ":" + port) + ");");
                        pool.execute(() -> {
                            try {
                                JSONObject info = MinecraftPinger.query(host, port, CONNECT_TIMEOUT_MS);
                                if (info != null) {
                                    found.incrementAndGet();
                                    saveServer(info);
                                    js("addFound(" + toJsLiteral(info) + ");");
                                }
                            } finally {
                                int n = done.incrementAndGet();
                                if (n % 500 == 0) js("log('Progress: " + n + " IPs checked...');");
                                slots.release();
                            }
                        });
                    }
                    pool.shutdown();
                    pool.awaitTermination(1, TimeUnit.MINUTES);
                } catch (InterruptedException ignored) {
                    pool.shutdownNow();
                } finally {
                    String nextIp = longToIp(Math.min(startAddr + dispatched, 0xFFFFFFFFL)) + ":" + port;
                    prefs.edit().putString("lastIp", nextIp).apply();
                    final int checked = done.get();
                    js("scanCompleted();");
                    js("log(" + JSONObject.quote("\u2705 Scan finished. Checked " + checked + " IPs, found "
                            + found.get() + ". Next start: " + nextIp) + ");");
                    isScanning = false;
                }
            }).start();
        }

        @JavascriptInterface
        public void loadFoundServers() {
            try {
                String json = foundPrefs.getString("servers", "[]")
                        .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029");
                runOnUiThread(() -> webView.evaluateJavascript("renderFoundServers(" + json + ");", null));
            } catch (Exception e) {
                runOnUiThread(() -> webView.evaluateJavascript("renderFoundServers([]);", null));
            }
        }

        @JavascriptInterface
        public void stopScan() {
            isScanning = false;
            js("log('Stopping scan...');");
        }

        @JavascriptInterface
        public void continueFromLast() {
            String lastIp = prefs.getString("lastIp", "0.0.0.0:25565");
            js("log(" + JSONObject.quote("Continuing from last saved: " + lastIp) + ");");
            js("devLog(" + JSONObject.quote("RESUMING FROM: " + lastIp) + ");");
            startScan(lastIp, 10000);
        }
    }
}
