param(
    [string]$BaseUrl = "https://beru-server.onrender.com"
)
$ErrorActionPreference = "Stop"

$env:JAVA_HOME = "C:\Program Files\Android\Android Studio\jbr"
$env:PATH = "$env:JAVA_HOME\bin;$env:PATH"
$SDK = "C:\Users\navee\AppData\Local\Android\Sdk"
$BT = "$SDK\build-tools\35.0.0"
$JAR = "$SDK\platforms\android-35\android.jar"
$ROOT = "C:\Users\navee\Downloads\test\beru-app\android"
$OUT_DIR = "C:\Users\navee\Downloads\test\beru-app"
$STATIC_DIR = "$OUT_DIR\static"
$KS = "$ROOT\beru-release.jks"

$ksPass = $null
foreach ($pw in @("beru1234", "beru2026", "android", "beru123456", "beruapp", "beru")) {
    & keytool -list -keystore $KS -storepass $pw 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        $ksPass = $pw
        break
    }
}
if (-not $ksPass) { throw "Could not unlock keystore $KS" }

function Build-Variant {
    param(
        [string]$Member,
        [string]$Pkg,
        [string]$AppLabel,
        [int]$VersionCode,
        [string]$VersionName,
        [string]$ApkFileName
    )

    $memberLower = $Member.ToLower()
    $pkgPath = $Pkg -replace '\.', '\'
    $work = "$ROOT\build_$memberLower"
    Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force "$work\src\$pkgPath", "$work\gen", "$work\classes", "$work\dex", "$work\compiled" | Out-Null

    $manifest = @"
<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="$Pkg"
    android:versionCode="$VersionCode"
    android:versionName="$VersionName">

    <uses-sdk android:minSdkVersion="24" android:targetSdkVersion="35" />
    <uses-permission android:name="android.permission.INTERNET" />
    <uses-permission android:name="android.permission.ACCESS_NETWORK_STATE" />
    <uses-permission android:name="android.permission.POST_NOTIFICATIONS" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_DATA_SYNC" />
    <uses-permission android:name="android.permission.RECEIVE_BOOT_COMPLETED" />
    <uses-permission android:name="android.permission.VIBRATE" />
    <uses-permission android:name="android.permission.WAKE_LOCK" />
    <uses-permission android:name="android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS" />
    <uses-permission android:name="android.permission.REQUEST_INSTALL_PACKAGES" />

    <application
        android:label="$AppLabel"
        android:icon="@mipmap/ic_launcher"
        android:roundIcon="@mipmap/ic_launcher"
        android:usesCleartextTraffic="true"
        android:hardwareAccelerated="true"
        android:theme="@android:style/Theme.Material.NoActionBar">

        <activity
            android:name=".MainActivity"
            android:exported="true"
            android:launchMode="singleTop"
            android:configChanges="orientation|screenSize|keyboardHidden|smallestScreenSize|screenLayout"
            android:windowSoftInputMode="adjustResize">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>

        <service
            android:name=".BeruNotifyService"
            android:exported="false"
            android:stopWithTask="false"
            android:foregroundServiceType="dataSync" />

        <receiver
            android:name=".BootReceiver"
            android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.BOOT_COMPLETED" />
                <action android:name="android.intent.action.MY_PACKAGE_REPLACED" />
            </intent-filter>
        </receiver>
    </application>
</manifest>
"@
    [System.IO.File]::WriteAllText("$work\AndroidManifest.xml", $manifest, (New-Object System.Text.UTF8Encoding($false)))

    $bootJava = @"
package $Pkg;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context context, Intent intent) {
        if (intent == null) return;
        String action = intent.getAction();
        if (Intent.ACTION_BOOT_COMPLETED.equals(action) || Intent.ACTION_MY_PACKAGE_REPLACED.equals(action)) {
            try {
                Intent svc = new Intent(context, BeruNotifyService.class);
                if (Build.VERSION.SDK_INT >= 26) {
                    context.startForegroundService(svc);
                } else {
                    context.startService(svc);
                }
            } catch (Exception ignored) {}
        }
    }
}
"@
    [System.IO.File]::WriteAllText("$work\src\$pkgPath\BootReceiver.java", $bootJava, (New-Object System.Text.UTF8Encoding($false)))

    $serviceJava = @"
package $Pkg;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.media.AudioAttributes;
import android.media.RingtoneManager;
import android.net.Uri;
import android.os.Build;
import android.os.IBinder;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.LinkedHashSet;
import java.util.Set;

public class BeruNotifyService extends Service {
    public static final String BASE_URL = "$BaseUrl";
    public static final String MEMBER = "$Member";
    public static final String MEMBER_LOWER = "$memberLower";
    public static final String APP_LABEL = "$AppLabel";
    public static final String EVENTS_URL = BASE_URL + "/api/" + MEMBER_LOWER + "/events";
    public static final String DROPS_URL = BASE_URL + "/api/" + MEMBER_LOWER + "/drops";

    public static final String CH_ALERTS = "beru_alerts_v2";
    public static final String CH_LIVE = "beru_live_status";
    private static final int LIVE_NOTIF_ID = 77;
    private static final String PREFS = "beru_prefs";
    private static final String KEY_SEEN_IDS = "seen_ids_v2";
    private static final String KEY_SEEDED = "seen_seeded_v2";

    private volatile boolean running = false;
    private Thread streamThread;
    private volatile HttpURLConnection activeConn;
    private static int notifSeq = 200;

    @Override
    public void onCreate() {
        super.onCreate();
        ensureChannels(this);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        ensureChannels(this);
        Notification live = buildLiveNotification();
        try {
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(LIVE_NOTIF_ID, live, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC);
            } else {
                startForeground(LIVE_NOTIF_ID, live);
            }
        } catch (Exception ignored) {
            try { startForeground(LIVE_NOTIF_ID, live); } catch (Exception ignored2) {}
        }

        if (!running) {
            running = true;
            streamThread = new Thread(this::sseLoop, "BeruSSE");
            streamThread.setDaemon(true);
            streamThread.start();
        }
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        try { if (activeConn != null) activeConn.disconnect(); } catch (Exception ignored) {}
        if (streamThread != null) streamThread.interrupt();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    public static void ensureChannels(Context ctx) {
        if (Build.VERSION.SDK_INT < 26) return;
        NotificationManager nm = (NotificationManager) ctx.getSystemService(NOTIFICATION_SERVICE);
        if (nm == null) return;

        NotificationChannel live = new NotificationChannel(
                CH_LIVE,
                APP_LABEL + " Live Connection",
                NotificationManager.IMPORTANCE_MIN
        );
        live.setDescription("Keeps instant alerts connected in the background");
        live.setShowBadge(false);
        live.enableLights(false);
        live.enableVibration(false);
        nm.createNotificationChannel(live);

        NotificationChannel alerts = new NotificationChannel(
                CH_ALERTS,
                APP_LABEL + " Instant Alerts",
                NotificationManager.IMPORTANCE_HIGH
        );
        alerts.setDescription("Heads-up instant notifications for every new drop, chat, or update");
        alerts.enableVibration(true);
        alerts.setVibrationPattern(new long[]{0, 180, 90, 180});
        alerts.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
        Uri sound = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION);
        AudioAttributes aa = new AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_NOTIFICATION)
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                .build();
        alerts.setSound(sound, aa);
        nm.createNotificationChannel(alerts);
    }

    private Notification buildLiveNotification() {
        Intent tap = new Intent(this, MainActivity.class);
        tap.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent pi = PendingIntent.getActivity(
                this, 10, tap, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, CH_LIVE)
                : new Notification.Builder(this);
        b.setSmallIcon(android.R.drawable.stat_notify_sync_noanim)
         .setContentTitle(APP_LABEL)
         .setContentText("Instant alerts active")
         .setOngoing(true)
         .setOnlyAlertOnce(true)
         .setContentIntent(pi);
        return b.build();
    }

    public static synchronized boolean markSeenAndCheckNew(Context ctx, String id) {
        if (id == null || id.isEmpty()) return false;
        SharedPreferences sp = ctx.getSharedPreferences(PREFS, MODE_PRIVATE);
        String raw = sp.getString(KEY_SEEN_IDS, "");
        LinkedHashSet<String> set = new LinkedHashSet<>();
        if (!raw.isEmpty()) {
            for (String s : raw.split(",")) {
                if (!s.isEmpty()) set.add(s);
            }
        }
        if (set.contains(id)) return false;
        set.add(id);
        while (set.size() > 200) {
            String first = set.iterator().next();
            set.remove(first);
        }
        StringBuilder sb = new StringBuilder();
        for (String s : set) {
            if (sb.length() > 0) sb.append(",");
            sb.append(s);
        }
        sp.edit().putString(KEY_SEEN_IDS, sb.toString()).apply();
        return true;
    }

    public static void showAlert(Context ctx, String title, String body, String dropId, boolean highPriority) {
        try {
            ensureChannels(ctx);
            if (Build.VERSION.SDK_INT >= 33) {
                if (ctx.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                    return;
                }
            }
            NotificationManager nm = (NotificationManager) ctx.getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;
            Intent tap = new Intent(ctx, MainActivity.class);
            tap.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
            if (dropId != null && !dropId.isEmpty()) {
                tap.putExtra("drop_id", dropId);
            }
            int idNum = ++notifSeq;
            PendingIntent pi = PendingIntent.getActivity(
                    ctx, idNum, tap, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
            );
            Notification.Builder b = Build.VERSION.SDK_INT >= 26
                    ? new Notification.Builder(ctx, CH_ALERTS)
                    : new Notification.Builder(ctx);
            b.setSmallIcon(android.R.drawable.stat_sys_download_done)
             .setContentTitle((title == null || title.trim().isEmpty()) ? APP_LABEL : title)
             .setContentText((body == null || body.trim().isEmpty()) ? "New update received" : body)
             .setStyle(new Notification.BigTextStyle().bigText(body == null ? "" : body))
             .setAutoCancel(true)
             .setContentIntent(pi);
            if (Build.VERSION.SDK_INT < 26) {
                b.setPriority(Notification.PRIORITY_HIGH);
                b.setDefaults(Notification.DEFAULT_ALL);
            }
            nm.notify(idNum, b.build());
        } catch (Exception ignored) {}
    }

    private void catchUpDrops() {
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(DROPS_URL).openConnection();
            conn.setConnectTimeout(8000);
            conn.setReadTimeout(8000);
            if (conn.getResponseCode() != 200) return;
            BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream()));
            StringBuilder sb = new StringBuilder();
            String line;
            while ((line = br.readLine()) != null) sb.append(line);
            br.close();
            JSONObject obj = new JSONObject(sb.toString());
            JSONArray arr = obj.optJSONArray("drops");
            if (arr == null) return;
            SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
            boolean seeded = sp.getBoolean(KEY_SEEDED, false);
            if (!seeded) {
                for (int i = 0; i < Math.min(arr.length(), 150); i++) {
                    JSONObject d = arr.optJSONObject(i);
                    if (d != null) markSeenAndCheckNew(this, d.optString("id", ""));
                }
                sp.edit().putBoolean(KEY_SEEDED, true).apply();
                return;
            }
            int limit = Math.min(arr.length(), 10);
            for (int i = limit - 1; i >= 0; i--) {
                JSONObject d = arr.optJSONObject(i);
                if (d == null) continue;
                String id = d.optString("id", "");
                String sender = d.optString("sender", "Beru");
                String name = d.optString("name", "New drop");
                String fmt = d.optString("format", "").toUpperCase();
                String sub = d.optString("subtitle", "");
                if (!id.isEmpty() && markSeenAndCheckNew(this, id)) {
                    if (!sender.equalsIgnoreCase(MEMBER)) {
                        String title = APP_LABEL + " · " + sender + (fmt.isEmpty() ? "" : " (" + fmt + ")");
                        String body = sub.isEmpty() ? name : (name + " — " + sub);
                        showAlert(this, title, body, id, "high".equalsIgnoreCase(d.optString("priority", "")));
                    }
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private void handleEventJson(String raw) {
        try {
            JSONObject ev = new JSONObject(raw);
            String type = ev.optString("type", "");
            if ("new_drop".equals(type)) {
                if (!ev.optBoolean("notify", true)) return;
                JSONObject d = ev.optJSONObject("drop");
                if (d == null) return;
                String id = d.optString("id", "");
                String sender = d.optString("sender", "Beru");
                String target = ev.optString("target", d.optString("target", "all"));
                if (!"all".equalsIgnoreCase(target) && !MEMBER.equalsIgnoreCase(target) && !sender.equalsIgnoreCase(MEMBER)) {
                    return;
                }
                if (!id.isEmpty() && markSeenAndCheckNew(this, id) && !sender.equalsIgnoreCase(MEMBER)) {
                    String fmt = d.optString("format", "").toUpperCase();
                    String name = d.optString("name", "New drop");
                    String sub = d.optString("subtitle", "");
                    String title = APP_LABEL + " · " + sender + (fmt.isEmpty() ? "" : " (" + fmt + ")");
                    String body = sub.isEmpty() ? name : (name + " — " + sub);
                    showAlert(this, title, body, id, "high".equalsIgnoreCase(ev.optString("priority", "")));
                }
            } else if ("notify".equals(type)) {
                String nid = "notify:" + ev.optString("id", "");
                String target = ev.optString("target", "all");
                if (!"all".equalsIgnoreCase(target) && !MEMBER.equalsIgnoreCase(target)) return;
                if (nid.length() > 7 && markSeenAndCheckNew(this, nid)) {
                    showAlert(
                            this,
                            ev.optString("title", APP_LABEL),
                            ev.optString("body", "New alert"),
                            ev.optString("drop_id", ""),
                            "high".equalsIgnoreCase(ev.optString("priority", ""))
                    );
                }
            }
        } catch (Exception ignored) {}
    }

    private void sseLoop() {
        long backoffMs = 1500;
        while (running) {
            HttpURLConnection conn = null;
            try {
                catchUpDrops();
                conn = (HttpURLConnection) new URL(EVENTS_URL).openConnection();
                activeConn = conn;
                conn.setRequestProperty("Accept", "text/event-stream");
                conn.setRequestProperty("Cache-Control", "no-cache");
                conn.setConnectTimeout(10000);
                conn.setReadTimeout(45000);
                conn.connect();
                if (conn.getResponseCode() == 200) {
                    backoffMs = 1500;
                    BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream()));
                    String line;
                    while (running && (line = br.readLine()) != null) {
                        if (line.startsWith("data:")) {
                            String json = line.substring(5).trim();
                            if (!json.isEmpty()) handleEventJson(json);
                        }
                    }
                    br.close();
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) conn.disconnect();
                activeConn = null;
            }
            if (!running) break;
            try { Thread.sleep(backoffMs); } catch (InterruptedException ignored) { break; }
            backoffMs = Math.min(backoffMs * 2, 10000);
        }
    }
}
"@
    [System.IO.File]::WriteAllText("$work\src\$pkgPath\BeruNotifyService.java", $serviceJava, (New-Object System.Text.UTF8Encoding($false)))

    $mainJava = @"
package $Pkg;

import android.Manifest;
import android.app.Activity;
import android.app.DownloadManager;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.graphics.Color;
import android.media.MediaScannerConnection;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.view.Window;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
import android.webkit.JavascriptInterface;
import android.webkit.URLUtil;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import org.json.JSONObject;

import java.util.HashMap;
import java.util.Iterator;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class MainActivity extends Activity {
    private static final String BASE_URL = "$BaseUrl";
    private static final String MEMBER = "$Member";
    private static final String APP_LABEL = "$AppLabel";
    private static final String BERU_URL = BASE_URL + "/?me=" + MEMBER;
    private static final String PREFS = "beru_prefs";
    private static final String KEY_DL_MAP = "downloaded_map_v1";
    private static final int FILE_CHOOSER_REQ = 1001;
    private static final int NOTIF_PERM_REQ = 2001;

    private WebView webView;
    private ValueCallback<Uri[]> fileCallback;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private boolean alive = false;
    private final Map<String, Long> activeDownloads = new HashMap<>();
    private final Map<String, Long> activeStartMs = new HashMap<>();

    private final Runnable dlMonitorTask = new Runnable() {
        @Override
        public void run() {
            if (!alive || activeDownloads.isEmpty()) return;
            monitorDownloads();
            if (!activeDownloads.isEmpty()) {
                mainHandler.postDelayed(this, 350);
            }
        }
    };

    public class BeruBridge {
        @JavascriptInterface
        public void notify(String title, String body) {
            runOnUiThread(() -> BeruNotifyService.showAlert(MainActivity.this, title, body, "", true));
        }

        @JavascriptInterface
        public void notify(String title, String body, String dropId) {
            if (dropId != null && !dropId.isEmpty()) {
                BeruNotifyService.markSeenAndCheckNew(MainActivity.this, dropId);
            }
            runOnUiThread(() -> BeruNotifyService.showAlert(MainActivity.this, title, body, dropId == null ? "" : dropId, true));
        }

        @JavascriptInterface
        public void requestBatteryExemption() {
            runOnUiThread(() -> {
                if (Build.VERSION.SDK_INT >= 23) {
                    try {
                        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
                        if (pm != null && !pm.isIgnoringBatteryOptimizations(getPackageName())) {
                            Intent i = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
                            i.setData(Uri.parse("package:" + getPackageName()));
                            startActivity(i);
                        }
                    } catch (Exception ignored) {}
                }
            });
        }

        @JavascriptInterface
        public void download(String url, String filename) {
            runOnUiThread(() -> beginTrackedDownload(filename, url, filename, "application/octet-stream"));
        }

        @JavascriptInterface
        public void startDownload(String dropId, String url, String filename, String mime) {
            runOnUiThread(() -> beginTrackedDownload(dropId, url, filename, mime));
        }

        @JavascriptInterface
        public void cancelDownload(String dropId) {
            runOnUiThread(() -> {
                Long dlId = activeDownloads.remove(dropId);
                activeStartMs.remove(dropId);
                if (dlId != null) {
                    DownloadManager dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
                    if (dm != null) dm.remove(dlId);
                }
                evalJs("window.__beruDlCancelled && window.__beruDlCancelled(" + JSONObject.quote(dropId) + ")");
            });
        }

        @JavascriptInterface
        public boolean isDownloaded(String dropId) {
            return getValidDownloadId(dropId) > 0;
        }

        @JavascriptInterface
        public String getDownloadedMap() {
            JSONObject out = new JSONObject();
            try {
                JSONObject map = readDlMap();
                Iterator<String> it = map.keys();
                while (it.hasNext()) {
                    String k = it.next();
                    long dlId = map.optLong(k, -1);
                    if (dlId > 0 && isDownloadComplete(dlId)) {
                        out.put(k, true);
                    }
                }
            } catch (Exception ignored) {}
            return out.toString();
        }

        @JavascriptInterface
        public boolean openDownloaded(String dropId) {
            long dlId = getValidDownloadId(dropId);
            if (dlId <= 0) return false;
            runOnUiThread(() -> openDownloadById(dlId));
            return true;
        }
    }

    private void evalJs(String js) {
        if (webView == null) return;
        runOnUiThread(() -> {
            try { webView.evaluateJavascript(js, null); } catch (Exception ignored) {}
        });
    }

    private JSONObject readDlMap() {
        try {
            String raw = getSharedPreferences(PREFS, MODE_PRIVATE).getString(KEY_DL_MAP, "{}");
            return new JSONObject(raw);
        } catch (Exception e) {
            return new JSONObject();
        }
    }

    private void saveDlId(String dropId, long dlId) {
        try {
            JSONObject map = readDlMap();
            map.put(dropId, dlId);
            getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_DL_MAP, map.toString()).apply();
        } catch (Exception ignored) {}
    }

    private long getValidDownloadId(String dropId) {
        long dlId = readDlMap().optLong(dropId, -1);
        if (dlId > 0 && isDownloadComplete(dlId)) return dlId;
        return -1;
    }

    private boolean isDownloadComplete(long dlId) {
        DownloadManager dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
        if (dm == null) return false;
        Cursor c = null;
        try {
            c = dm.query(new DownloadManager.Query().setFilterById(dlId));
            if (c != null && c.moveToFirst()) {
                int st = c.getInt(c.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS));
                if (st == DownloadManager.STATUS_SUCCESSFUL) {
                    Uri u = dm.getUriForDownloadedFile(dlId);
                    return u != null;
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (c != null) c.close();
        }
        return false;
    }

    private void openDownloadById(long dlId) {
        DownloadManager dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
        if (dm == null) return;
        try {
            Uri uri = dm.getUriForDownloadedFile(dlId);
            if (uri == null) {
                Toast.makeText(this, "File not found on device", Toast.LENGTH_SHORT).show();
                return;
            }
            String mime = dm.getMimeTypeForDownloadedFile(dlId);
            String title = "";
            Cursor c = dm.query(new DownloadManager.Query().setFilterById(dlId));
            if (c != null && c.moveToFirst()) {
                title = c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_TITLE));
                c.close();
            }
            if (title != null && title.toLowerCase().endsWith(".apk")) {
                mime = "application/vnd.android.package-archive";
            }
            if (mime == null || mime.isEmpty()) mime = "*/*";

            Intent intent = new Intent(Intent.ACTION_VIEW);
            intent.setDataAndType(uri, mime);
            intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
            startActivity(intent);
        } catch (Exception e) {
            Toast.makeText(this, "No app to open this file", Toast.LENGTH_SHORT).show();
        }
    }

    private void beginTrackedDownload(String dropId, String url, String filename, String mime) {
        try {
            String safeName = (filename == null || filename.trim().isEmpty()) ? "beru_file" : filename.trim();
            String safeMime = (mime == null || mime.trim().isEmpty()) ? "application/octet-stream" : mime.trim();
            if (safeName.toLowerCase().endsWith(".apk")) {
                safeMime = "application/vnd.android.package-archive";
            }
            boolean isVideo = safeMime.startsWith("video/") || safeName.toLowerCase().matches(".*\\.(mp4|mov|webm|mkv)$");
            boolean isImage = safeMime.startsWith("image/") || safeName.toLowerCase().matches(".*\\.(jpe?g|png|webp|gif)$");
            DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
            req.setMimeType(safeMime);
            req.setTitle(safeName);
            req.setDescription("Downloading via " + APP_LABEL);
            req.setAllowedOverMetered(true);
            req.setAllowedOverRoaming(true);
            req.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            if (isVideo) {
                req.setDestinationInExternalPublicDir(Environment.DIRECTORY_MOVIES, "Beru/" + safeName);
            } else if (isImage) {
                req.setDestinationInExternalPublicDir(Environment.DIRECTORY_PICTURES, "Beru/" + safeName);
            } else {
                req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, safeName);
            }
            req.allowScanningByMediaScanner();
            DownloadManager dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
            if (dm == null) return;
            long dlId = dm.enqueue(req);
            activeDownloads.put(dropId, dlId);
            activeStartMs.put(dropId, System.currentTimeMillis());
            mainHandler.removeCallbacks(dlMonitorTask);
            mainHandler.postDelayed(dlMonitorTask, 250);
            Toast.makeText(this, "Downloading " + safeName, Toast.LENGTH_SHORT).show();
        } catch (Exception e) {
            Toast.makeText(this, "Download failed", Toast.LENGTH_SHORT).show();
        }
    }

    private void monitorDownloads() {
        DownloadManager dm = (DownloadManager) getSystemService(DOWNLOAD_SERVICE);
        if (dm == null) return;
        Map<String, Long> snap = new HashMap<>(activeDownloads);
        for (Map.Entry<String, Long> e : snap.entrySet()) {
            String dropId = e.getKey();
            long dlId = e.getValue();
            Cursor c = null;
            try {
                c = dm.query(new DownloadManager.Query().setFilterById(dlId));
                if (c != null && c.moveToFirst()) {
                    int status = c.getInt(c.getColumnIndexOrThrow(DownloadManager.COLUMN_STATUS));
                    long done = c.getLong(c.getColumnIndexOrThrow(DownloadManager.COLUMN_BYTES_DOWNLOADED_SO_FAR));
                    long total = c.getLong(c.getColumnIndexOrThrow(DownloadManager.COLUMN_TOTAL_SIZE_BYTES));
                    String title = c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_TITLE));
                    String mime = c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_MEDIA_TYPE));

                    if (status == DownloadManager.STATUS_SUCCESSFUL) {
                        activeDownloads.remove(dropId);
                        activeStartMs.remove(dropId);
                        saveDlId(dropId, dlId);
                        try {
                            String localUri = c.getString(c.getColumnIndexOrThrow(DownloadManager.COLUMN_LOCAL_URI));
                            if (localUri != null && localUri.startsWith("file://")) {
                                String fsPath = Uri.parse(localUri).getPath();
                                if (fsPath != null) {
                                    MediaScannerConnection.scanFile(this, new String[]{fsPath}, new String[]{mime}, null);
                                }
                            }
                        } catch (Exception ignored) {}
                        evalJs("window.__beruDlDone && window.__beruDlDone(" + JSONObject.quote(dropId) + ", " + JSONObject.quote(title == null ? "" : title) + ", " + JSONObject.quote(mime == null ? "" : mime) + ", true)");
                    } else if (status == DownloadManager.STATUS_FAILED) {
                        activeDownloads.remove(dropId);
                        activeStartMs.remove(dropId);
                        evalJs("window.__beruDlDone && window.__beruDlDone(" + JSONObject.quote(dropId) + ", " + JSONObject.quote(title == null ? "" : title) + ", " + JSONObject.quote(mime == null ? "" : mime) + ", false)");
                    } else {
                        long start = activeStartMs.containsKey(dropId) ? activeStartMs.get(dropId) : System.currentTimeMillis();
                        double elapsed = Math.max(0.2, (System.currentTimeMillis() - start) / 1000.0);
                        long speed = (long) (done / elapsed);
                        int pct = total > 0 ? (int) Math.min(100, Math.round((done * 100.0) / total)) : -1;
                        evalJs("window.__beruDlProgress && window.__beruDlProgress(" + JSONObject.quote(dropId) + ", " + pct + ", " + done + ", " + total + ", " + speed + ")");
                    }
                }
            } catch (Exception ignored) {
            } finally {
                if (c != null) c.close();
            }
        }
    }

    private void startNotifyService() {
        try {
            Intent svc = new Intent(this, BeruNotifyService.class);
            if (Build.VERSION.SDK_INT >= 26) {
                startForegroundService(svc);
            } else {
                startService(svc);
            }
        } catch (Exception ignored) {}
    }

    private String targetUrlForIntent(Intent intent) {
        if (intent != null && intent.hasExtra("drop_id")) {
            String id = intent.getStringExtra("drop_id");
            if (id != null && !id.isEmpty()) {
                return BERU_URL + "&open=" + Uri.encode(id);
            }
        }
        return BERU_URL;
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (webView != null && intent != null && intent.hasExtra("drop_id")) {
            String id = intent.getStringExtra("drop_id");
            if (id != null && !id.isEmpty()) {
                webView.loadUrl(BERU_URL + "&open=" + Uri.encode(id));
            }
        }
    }

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        BeruNotifyService.ensureChannels(this);
        if (Build.VERSION.SDK_INT >= 33) {
            if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, NOTIF_PERM_REQ);
            }
        }

        Window win = getWindow();
        win.setStatusBarColor(Color.parseColor("#F7F5F2"));
        win.setNavigationBarColor(Color.parseColor("#F7F5F2"));
        win.getDecorView().setBackgroundColor(Color.parseColor("#F7F5F2"));

        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#F7F5F2"));
        setContentView(webView);

        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setAllowFileAccess(true);
        s.setAllowContentAccess(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.addJavascriptInterface(new BeruBridge(), "BeruAndroid");

        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, true);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                String host = uri.getHost() == null ? "" : uri.getHost();
                if (host.contains("onrender.com") || host.contains("trycloudflare.com") || host.equals("127.0.0.1") || host.equals("localhost")
                        || host.startsWith("10.") || host.startsWith("192.168.") || host.startsWith("172.")) {
                    return false;
                }
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, uri));
                } catch (Exception ignored) {}
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) {
                    String offline = "<html><body style='margin:0;height:100vh;background:#F7F5F2;color:#1E1919;"
                            + "font-family:sans-serif;display:flex;flex-direction:column;align-items:center;"
                            + "justify-content:center;text-align:center;padding:24px;'>"
                            + "<div style='width:84px;height:84px;border-radius:24px;background:#0061FF;"
                            + "color:#fff;font-size:34px;font-weight:800;display:flex;align-items:center;"
                            + "justify-content:center;margin-bottom:20px;'>B</div>"
                            + "<h2 style='margin:0 0 8px;'>" + APP_LABEL + " Offline</h2>"
                            + "<p style='color:#57514A;font-size:14px;margin:0 0 22px;'>Check internet connection and retry.</p>"
                            + "<a href='" + BERU_URL + "' style='background:#0061FF;color:#fff;padding:12px 26px;"
                            + "border-radius:12px;text-decoration:none;font-weight:700;'>Retry</a></body></html>";
                    view.loadDataWithBaseURL(null, offline, "text/html", "utf-8", null);
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = callback;
                try {
                    Intent intent = params.createIntent();
                    intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION);
                    startActivityForResult(intent, FILE_CHOOSER_REQ);
                    return true;
                } catch (Exception e) {
                    fileCallback = null;
                    Toast.makeText(MainActivity.this, "Cannot open file picker", Toast.LENGTH_SHORT).show();
                    return false;
                }
            }
        });

        webView.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String contentDisposition, String mimetype, long contentLength) {
                String filename = null;
                if (contentDisposition != null) {
                    Matcher mUtf = Pattern.compile("filename\\*=UTF-8''([^;\\r\\n]+)", Pattern.CASE_INSENSITIVE).matcher(contentDisposition);
                    if (mUtf.find()) {
                        filename = Uri.decode(mUtf.group(1).trim());
                    } else {
                        Matcher mAscii = Pattern.compile("filename=\"?([^\";\\r\\n]+)\"?", Pattern.CASE_INSENSITIVE).matcher(contentDisposition);
                        if (mAscii.find()) filename = mAscii.group(1).trim();
                    }
                }
                if (filename == null || filename.isEmpty()) {
                    filename = URLUtil.guessFileName(url, contentDisposition, mimetype);
                }
                beginTrackedDownload(filename, url, filename, mimetype);
            }
        });

        alive = true;
        webView.loadUrl(targetUrlForIntent(getIntent()));
        startNotifyService();
    }

    @Override
    protected void onDestroy() {
        alive = false;
        mainHandler.removeCallbacksAndMessages(null);
        super.onDestroy();
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == FILE_CHOOSER_REQ && fileCallback != null) {
            Uri[] results = WebChromeClient.FileChooserParams.parseResult(resultCode, data);
            fileCallback.onReceiveValue(results);
            fileCallback = null;
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    @Override
    public void onBackPressed() {
        if (webView == null) {
            super.onBackPressed();
            return;
        }
        webView.evaluateJavascript(
            "(function(){ return window.__beruHandleBack ? window.__beruHandleBack() : 'exit'; })()",
            value -> {
                if (value != null && value.contains("handled")) return;
                if (webView.canGoBack()) {
                    webView.goBack();
                } else {
                    MainActivity.super.onBackPressed();
                }
            }
        );
    }
}
"@
    [System.IO.File]::WriteAllText("$work\src\$pkgPath\MainActivity.java", $mainJava, (New-Object System.Text.UTF8Encoding($false)))

    & "$BT\aapt2.exe" compile --dir "$ROOT\res" -o "$work\compiled\res.zip"
    & "$BT\aapt2.exe" link -o "$work\unsigned.apk" -I $JAR --manifest "$work\AndroidManifest.xml" --java "$work\gen" "$work\compiled\res.zip" --auto-add-overlay

    $srcs = @(Get-ChildItem "$work\src", "$work\gen" -Filter "*.java" -Recurse | ForEach-Object { $_.FullName })
    & "$env:JAVA_HOME\bin\javac.exe" -source 11 -target 11 -cp $JAR -d "$work\classes" $srcs

    $classFiles = @(Get-ChildItem "$work\classes" -Filter "*.class" -Recurse | ForEach-Object { $_.FullName })
    & "$BT\d8.bat" --lib $JAR --output "$work\dex" $classFiles

    Copy-Item "$work\unsigned.apk" "$work\with_dex.apk" -Force
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::Open("$work\with_dex.apk", "Update")
    [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, "$work\dex\classes.dex", "classes.dex") | Out-Null
    $zip.Dispose()

    & "$BT\zipalign.exe" -f 4 "$work\with_dex.apk" "$work\aligned.apk"
    $outApk = "$OUT_DIR\$ApkFileName"
    & "$BT\apksigner.bat" sign --ks $KS --ks-pass "pass:$ksPass" --out $outApk "$work\aligned.apk"
    Copy-Item $outApk "$STATIC_DIR\$ApkFileName" -Force
    Write-Host "BUILT: $ApkFileName ($((Get-Item $outApk).Length) bytes)"
    & "$BT\apksigner.bat" verify --verbose $outApk | Select-String "v2 scheme|v3 scheme|Number of signers"
}

Build-Variant -Member "Neo" -Pkg "com.neo.beru" -AppLabel "Beru Neo" -VersionCode 10 -VersionName "4.0.0" -ApkFileName "BeruNeo.apk"
Build-Variant -Member "Krish" -Pkg "com.neo.beru.krish" -AppLabel "Beru Krish" -VersionCode 6 -VersionName "4.0.0" -ApkFileName "BeruKrish.apk"
