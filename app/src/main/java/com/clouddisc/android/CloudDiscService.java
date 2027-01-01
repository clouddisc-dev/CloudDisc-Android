package com.clouddisc.android;

import android.app.ActivityManager;
import android.app.ApplicationExitInfo;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.net.ConnectivityManager;
import android.net.NetworkInfo;
import android.net.wifi.WifiManager;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.drawable.Drawable;
import android.media.MediaMetadata;
import android.media.session.MediaSession;
import android.media.session.PlaybackState;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.Log;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.io.BufferedReader;
import java.io.File;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.lang.ref.WeakReference;
import java.util.concurrent.TimeUnit;

import org.json.JSONObject;

/** 前台服务 + 进程内看门狗；不使用外部终端、脚本或第二套业务服务。 */
public final class CloudDiscService extends Service {
    public static final String ACTION_START = "com.clouddisc.android.action.START";
    public static final String ACTION_STOP = "com.clouddisc.android.action.STOP";
    public static final String ACTION_RESTART = "com.clouddisc.android.action.RESTART";
    private static final String ACTION_MEDIA_COMMAND = "com.clouddisc.android.action.MEDIA_COMMAND";
    private static final String EXTRA_MEDIA_COMMAND = "media_command";
    private static final String TAG = "CloudDiscService";
    private static final String PREFS = "clouddisc_runtime";
    private static final String USER_STOPPED = "user_stopped";
    private static final String LIBRARY_PATH = "library_path";
    private static final String CHANNEL = "backend";
    private static final String MEDIA_CHANNEL = "media_playback";
    private static final int NOTIFICATION_ID = 18765;
    private static volatile boolean running = false;
    private static WeakReference<CloudDiscService> activeService = new WeakReference<>(null);

    private ScheduledExecutorService watchdog;
    private ScheduledFuture<?> watchdogFuture;
    private java.util.concurrent.ExecutorService pythonExecutor;
    private PowerManager.WakeLock wakeLock;
    private WifiManager.WifiLock wifiLock;
    private volatile boolean appForeground = false;
    private volatile boolean backgroundDownloadActive = false;
    private boolean destroyed = false;
    private boolean restarting = false;
    private int generation = 0;
    private int failures = 0;
    private String notificationState = "";
    private MediaSession mediaSession;
    private boolean mediaActive = false;
    private volatile boolean mediaPlaying = false;
    private String mediaTitle = "";
    private String mediaArtist = "";
    private Bitmap mediaArtwork;

    public static boolean isRunning() { return running; }
    public static boolean isUserStopped(Context context) {
        return context.getSharedPreferences(PREFS, MODE_PRIVATE).getBoolean(USER_STOPPED, false);
    }

    /** Android 15/16 没有此运行时权限；旧系统始终按已具备处理。 */
    public static boolean hasLocalNetworkAccess(Context context) {
        return Build.VERSION.SDK_INT < 37 || context.checkSelfPermission("android.permission.ACCESS_LOCAL_NETWORK")
                == PackageManager.PERMISSION_GRANTED;
    }

    public static File defaultLibrary(Context context) {
        File external = context.getExternalFilesDir("Music");
        if (external == null) external = new File(context.getFilesDir(), "Music");
        return new File(external, "云碟曲库");
    }

    public static String getLibraryPath(Context context) {
        return context.getSharedPreferences(PREFS, MODE_PRIVATE).getString(
                LIBRARY_PATH, defaultLibrary(context).getAbsolutePath());
    }

    public static void saveLibraryPath(Context context, String path) {
        context.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(LIBRARY_PATH, path).apply();
    }

    public static void start(Context context) {
        context.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(USER_STOPPED, false).apply();
        Intent intent = new Intent(context, CloudDiscService.class).setAction(ACTION_START);
        context.startForegroundService(intent);
    }

    public static void restart(Context context) {
        context.getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(USER_STOPPED, false).apply();
        Intent intent = new Intent(context, CloudDiscService.class).setAction(ACTION_RESTART);
        context.startForegroundService(intent);
    }

    @Override public void onCreate() {
        super.onCreate();
        activeService = new WeakReference<>(this);
        logPreviousExit();
        createNotificationChannel();
        initializeMediaSession();
        startInForeground("正在启动本地内核…");
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "clouddisc:backend");
        wakeLock.setReferenceCounted(false);
        WifiManager wifi = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
        wifiLock = wifi.createWifiLock(WifiManager.WIFI_MODE_FULL, "clouddisc:network");
        wifiLock.setReferenceCounted(false);
        watchdog = Executors.newSingleThreadScheduledExecutor();
        pythonExecutor = Executors.newSingleThreadExecutor();
        // Chaquopy 首次初始化可能解压并加载运行库，与 HTTP 启动一样放到后台串行执行。
        pythonExecutor.execute(() -> {
            try {
                if (!Python.isStarted()) Python.start(new AndroidPlatform(getApplicationContext()));
            } catch (Throwable error) {
                Log.e(TAG, "初始化 Python 失败", error);
                scheduleRestart();
            }
        });
        scheduleWatchdog(8);
    }

    private void initializeMediaSession() {
        mediaSession = new MediaSession(this, "CloudDiscPlayer");
        mediaSession.setFlags(MediaSession.FLAG_HANDLES_MEDIA_BUTTONS | MediaSession.FLAG_HANDLES_TRANSPORT_CONTROLS);
        mediaSession.setCallback(new MediaSession.Callback() {
            @Override public void onPlay() { dispatchMediaCommand("play"); }
            @Override public void onPause() { dispatchMediaCommand("pause"); }
            @Override public void onSkipToNext() { dispatchMediaCommand("next"); }
            @Override public void onSkipToPrevious() { dispatchMediaCommand("previous"); }
            @Override public void onStop() { dispatchMediaCommand("pause"); }
        });
        mediaSession.setSessionActivity(activityIntent());
        mediaSession.setActive(true);
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent == null ? ACTION_START : intent.getAction();
        if (ACTION_MEDIA_COMMAND.equals(action)) {
            dispatchMediaCommand(intent == null ? "" : intent.getStringExtra(EXTRA_MEDIA_COMMAND));
            return START_STICKY;
        }
        if (ACTION_STOP.equals(action)) {
            getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(USER_STOPPED, true).apply();
            stopSelf();
            return START_NOT_STICKY;
        }
        if (ACTION_RESTART.equals(action)) {
            getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(USER_STOPPED, false).apply();
            if (running && !restarting) restartPython(); else launchPython();
            return START_STICKY;
        }
        if (isUserStopped(this) && intent == null) {
            stopSelf();
            return START_NOT_STICKY;
        }
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putBoolean(USER_STOPPED, false).apply();
        launchPython();
        return START_STICKY;
    }

    private void dispatchMediaCommand(String command) {
        if (command == null || command.isEmpty()) return;
        MainActivity.dispatchMediaCommand(this, command);
    }

    private synchronized void launchPython() {
        if (destroyed || restarting || running || isUserStopped(this)) return;
        if (!hasLocalNetworkAccess(this)) {
            failures = 0;
            updateNotification("等待本地网络权限");
            Log.w(TAG, "Android 17 本地网络权限未授予，暂不启动回环 HTTP 内核");
            return;
        }
        running = true;
        failures = 0;
        final int token = ++generation;
        if (pythonExecutor == null || pythonExecutor.isShutdown()) pythonExecutor = Executors.newSingleThreadExecutor();
        updateNotification("正在连接本地核心…");
        final File data = new File(getFilesDir(), "YunDieMusic");
        final File library = new File(getLibraryPath(this));
        final File cache = new File(getCacheDir(), "python");
        if (!data.mkdirs() && !data.isDirectory()) Log.e(TAG, "无法创建数据目录");
        if (!library.mkdirs() && !library.isDirectory()) Log.e(TAG, "无法创建曲库目录");
        if (!cache.mkdirs() && !cache.isDirectory()) Log.e(TAG, "无法创建缓存目录");
        final String nativeDir = getApplicationInfo().nativeLibraryDir;
        pythonExecutor.execute(() -> {
            try {
                Python py = Python.getInstance();
                py.getModule("clouddisc_bootstrap").callAttr("start", data.getAbsolutePath(),
                        library.getAbsolutePath(), cache.getAbsolutePath(), nativeDir);
                if (!destroyed) Log.w(TAG, "Python 服务意外返回");
            } catch (Throwable error) {
                if (!destroyed) Log.e(TAG, "Python 服务退出", error);
            } finally {
                boolean restart;
                synchronized (CloudDiscService.this) {
                    restart = token == generation && !destroyed && !restarting && !isUserStopped(CloudDiscService.this);
                    if (token == generation) running = false;
                }
                if (restart) scheduleRestart();
            }
        });
    }

    private boolean shouldWatch() { return appForeground || mediaPlaying || backgroundDownloadActive; }

    private synchronized void cancelWatchdog() {
        if (watchdogFuture != null) { watchdogFuture.cancel(false); watchdogFuture = null; }
    }

    private synchronized void scheduleWatchdog(long seconds) {
        if (destroyed || watchdog == null || watchdog.isShutdown() || isUserStopped(this)) return;
        cancelWatchdog();
        watchdogFuture = watchdog.schedule(this::runWatchdog, Math.max(1, seconds), TimeUnit.SECONDS);
    }

    private long watchdogDelay() {
        if (failures > 0) return Math.min(300, 30L << Math.min(4, failures - 1));
        return backgroundDownloadActive && !appForeground ? 10 : 60;
    }

    private void runWatchdog() {
        try { checkBackend(); }
        finally {
            if (shouldWatch()) scheduleWatchdog(watchdogDelay());
            else cancelWatchdog();
        }
    }

    public static void setAppForeground(boolean foreground) {
        CloudDiscService service = activeService.get();
        if (service != null) service.onAppForeground(foreground);
    }

    private void onAppForeground(boolean foreground) {
        appForeground = foreground;
        if (foreground) {
            backgroundDownloadActive = false;
            updateWakeLocks();
            scheduleWatchdog(1);
        } else {
            updateWakeLocks();
            cancelWatchdog();
            refreshBackgroundDownloads();
        }
    }

    private void refreshBackgroundDownloads() {
        if (watchdog == null || watchdog.isShutdown()) return;
        watchdog.execute(() -> {
            Boolean active = readDownloadActive();
            if (active != null) backgroundDownloadActive = active;
            updateWakeLocks();
            if (shouldWatch()) scheduleWatchdog(Boolean.TRUE.equals(active) ? 4 : 15);
            else if (active == null) scheduleWatchdog(15);
            else cancelWatchdog();
        });
    }

    /** null 表示读取失败；true/false 表示后台确有/没有运行中的下载。 */
    private Boolean readDownloadActive() {
        HttpURLConnection connection = null;
        try {
            connection = (HttpURLConnection) new URL(BuildConfig.API_BASE + "/power-stats").openConnection();
            connection.setConnectTimeout(1600); connection.setReadTimeout(2200);
            int code = connection.getResponseCode();
            BufferedReader reader = new BufferedReader(new InputStreamReader(
                    code >= 400 ? connection.getErrorStream() : connection.getInputStream(), StandardCharsets.UTF_8));
            StringBuilder body = new StringBuilder(); String line;
            while ((line = reader.readLine()) != null) body.append(line);
            reader.close();
            return code == 200 && new JSONObject(body.toString()).optInt("activeJobs", 0) > 0;
        } catch (Throwable error) { return null; }
        finally { if (connection != null) connection.disconnect(); }
    }

    private synchronized void updateWakeLocks() {
        boolean needed = !appForeground && (mediaPlaying || backgroundDownloadActive) && !destroyed;
        if (wakeLock != null) {
            if (needed && !wakeLock.isHeld()) wakeLock.acquire();
            else if (!needed && wakeLock.isHeld()) wakeLock.release();
        }
        boolean wifiNeeded = needed && isWifiConnected();
        if (wifiLock != null) {
            if (wifiNeeded && !wifiLock.isHeld()) wifiLock.acquire();
            else if (!wifiNeeded && wifiLock.isHeld()) wifiLock.release();
        }
    }

    private boolean isWifiConnected() {
        try {
            ConnectivityManager manager = (ConnectivityManager) getSystemService(CONNECTIVITY_SERVICE);
            NetworkInfo info = manager == null ? null : manager.getActiveNetworkInfo();
            return info != null && info.isConnected() && info.getType() == ConnectivityManager.TYPE_WIFI;
        } catch (Throwable error) { return false; }
    }

    private void checkBackend() {
        if (destroyed || restarting || isUserStopped(this)) return;
        if (!running) { launchPython(); return; }
        boolean ok = false;
        if (backgroundDownloadActive && !appForeground) {
            Boolean active = readDownloadActive();
            ok = active != null;
            if (ok) { backgroundDownloadActive = active; updateWakeLocks(); }
        } else {
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(BuildConfig.API_BASE + "/health").openConnection();
                connection.setConnectTimeout(1800); connection.setReadTimeout(2500);
                int code = connection.getResponseCode();
                BufferedReader reader = new BufferedReader(new InputStreamReader(
                        code >= 400 ? connection.getErrorStream() : connection.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder body = new StringBuilder(); String line;
                while ((line = reader.readLine()) != null) body.append(line);
                reader.close();
                ok = code == 200 && body.toString().replace(" ", "").contains("\"ok\":true");
            } catch (Throwable error) {
                Log.d(TAG, "健康检查未通过：" + error.getClass().getSimpleName());
            } finally { if (connection != null) connection.disconnect(); }
        }
        synchronized (this) { failures = ok ? 0 : failures + 1; }
        if (ok) updateNotification("后台服务运行中");
        else updateNotification("服务暂不可达（" + failures + "/3）");
        if (failures >= 3) restartPython();
    }

    private synchronized void restartPython() {
        if (destroyed || restarting || isUserStopped(this)) return;
        restarting = true;
        generation++;
        running = false;
        updateNotification("正在自动恢复本地服务…");
        watchdog.execute(() -> {
            try {
                if (Python.isStarted()) Python.getInstance().getModule("clouddisc_bootstrap").callAttr("stop");
                Thread.sleep(1200);
            } catch (Throwable error) {
                Log.w(TAG, "重启前停止旧内核时发生异常", error);
            } finally {
                synchronized (CloudDiscService.this) { restarting = false; failures = 0; }
                if (!destroyed && !isUserStopped(this)) launchPython();
            }
        });
    }

    private void scheduleRestart() {
        if (destroyed || watchdog == null || watchdog.isShutdown() || isUserStopped(this)) return;
        watchdog.schedule(this::restartPython, 2, TimeUnit.SECONDS);
    }

    private void createNotificationChannel() {
        NotificationChannel channel = new NotificationChannel(CHANNEL, "云碟后台服务", NotificationManager.IMPORTANCE_LOW);
        channel.setDescription("显示本地服务与媒体播放状态");
        channel.setShowBadge(false);
        channel.enableLights(false);
        channel.enableVibration(false);
        getSystemService(NotificationManager.class).createNotificationChannel(channel);

        NotificationChannel playback = new NotificationChannel(MEDIA_CHANNEL, "音乐播放控制", NotificationManager.IMPORTANCE_LOW);
        playback.setDescription("原子岛、锁屏与通知栏使用的歌曲信息和播放控制");
        playback.setShowBadge(false);
        playback.enableLights(false);
        playback.enableVibration(false);
        playback.setSound(null, null);
        playback.setLockscreenVisibility(Notification.VISIBILITY_PUBLIC);
        getSystemService(NotificationManager.class).createNotificationChannel(playback);
    }

    private PendingIntent activityIntent() {
        return PendingIntent.getActivity(this, 0, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    private Notification.Action mediaAction(String command, int icon, String title, int requestCode) {
        Intent intent = new Intent(this, CloudDiscService.class)
                .setAction(ACTION_MEDIA_COMMAND).putExtra(EXTRA_MEDIA_COMMAND, command);
        PendingIntent pending = PendingIntent.getService(this, requestCode, intent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Action.Builder(icon, title, pending).build();
    }

    private Bitmap artwork() {
        if (mediaArtwork != null) return mediaArtwork;
        Drawable drawable = getResources().getDrawable(R.drawable.ic_launcher, null);
        mediaArtwork = Bitmap.createBitmap(512, 512, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(mediaArtwork);
        drawable.setBounds(0, 0, 512, 512);
        drawable.draw(canvas);
        return mediaArtwork;
    }

    private Notification notification(String text) {
        boolean hasTrack = mediaActive && !mediaTitle.isEmpty();
        Notification.Builder builder = new Notification.Builder(this, hasTrack ? MEDIA_CHANNEL : CHANNEL)
                .setSmallIcon(R.drawable.ic_launcher)
                .setContentTitle(hasTrack ? mediaTitle : "云碟音乐")
                .setContentText(hasTrack
                        ? (mediaArtist.isEmpty() ? "未知歌手" : mediaArtist) + (mediaPlaying ? " · 正在播放" : " · 已暂停")
                        : text)
                .setContentIntent(activityIntent())
                // OriginOS 限制 ongoing 通知的锁屏提醒；媒体卡片交给系统按媒体会话展示。
                .setOngoing(!hasTrack)
                .setShowWhen(!hasTrack)
                .setOnlyAlertOnce(true)
                .setVisibility(Notification.VISIBILITY_PUBLIC)
                .setColor(Color.rgb(132, 91, 45));
        if (hasTrack) {
            builder.setLargeIcon(artwork());
            builder.setCategory("media")
                    .addAction(mediaAction("previous", android.R.drawable.ic_media_previous, "上一曲", 10))
                    .addAction(mediaAction("toggle", mediaPlaying ? android.R.drawable.ic_media_pause : android.R.drawable.ic_media_play,
                            mediaPlaying ? "暂停" : "播放", 11))
                    .addAction(mediaAction("next", android.R.drawable.ic_media_next, "下一曲", 12));
            if (mediaSession != null) {
                builder.setStyle(new Notification.MediaStyle()
                        .setMediaSession(mediaSession.getSessionToken())
                        .setShowActionsInCompactView(0, 1, 2));
            }
        } else {
            builder.setCategory(Notification.CATEGORY_SERVICE);
            Intent stopIntent = new Intent(this, CloudDiscService.class).setAction(ACTION_STOP);
            PendingIntent stopPending = PendingIntent.getService(this, 1, stopIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
            builder.addAction(new Notification.Action.Builder(null, "停止", stopPending).build());
        }
        return builder.build();
    }

    private void startInForeground(String text) {
        Notification notification = notification(text);
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(NOTIFICATION_ID, notification,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE | ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK);
        } else {
            // Android 12/13 尚未引入 specialUse，使用系统默认前台服务分类。
            startForeground(NOTIFICATION_ID, notification);
        }
    }

    private void updateNotification(String text) {
        if (destroyed || text.equals(notificationState)) return;
        notificationState = text;
        getSystemService(NotificationManager.class).notify(NOTIFICATION_ID, notification(text));
    }

    public static void updateMediaState(String json) {
        CloudDiscService service = activeService.get();
        if (service == null) return;
        try {
            service.applyMediaState(new JSONObject(json == null ? "{}" : json));
        } catch (Exception error) {
            Log.d(TAG, "忽略无效的媒体状态", error);
        }
    }

    public static void clearMediaState() {
        CloudDiscService service = activeService.get();
        if (service != null) service.applyMediaState(new JSONObject());
    }

    private synchronized void applyMediaState(JSONObject state) {
        boolean wasPlaying = mediaPlaying;
        mediaActive = state.optBoolean("active", false);
        mediaTitle = state.optString("title", "").trim();
        mediaArtist = state.optString("artist", "").trim();
        mediaPlaying = mediaActive && state.optBoolean("playing", false);
        long duration = Math.max(0, state.optLong("duration", 0));
        long position = Math.max(0, state.optLong("position", 0));
        if (mediaSession != null) {
            if (mediaActive) {
                mediaSession.setMetadata(new MediaMetadata.Builder()
                        .putString(MediaMetadata.METADATA_KEY_TITLE, mediaTitle)
                        .putString(MediaMetadata.METADATA_KEY_ARTIST, mediaArtist)
                        .putString(MediaMetadata.METADATA_KEY_DISPLAY_TITLE, mediaTitle)
                        .putString(MediaMetadata.METADATA_KEY_DISPLAY_SUBTITLE, mediaArtist)
                        .putBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART, artwork())
                        .putBitmap(MediaMetadata.METADATA_KEY_DISPLAY_ICON, artwork())
                        .putLong(MediaMetadata.METADATA_KEY_DURATION, duration)
                        .build());
                mediaSession.setPlaybackState(new PlaybackState.Builder()
                        .setActions(PlaybackState.ACTION_PLAY | PlaybackState.ACTION_PAUSE
                                | PlaybackState.ACTION_PLAY_PAUSE | PlaybackState.ACTION_SKIP_TO_NEXT
                                | PlaybackState.ACTION_SKIP_TO_PREVIOUS)
                        .setState(mediaPlaying ? PlaybackState.STATE_PLAYING : PlaybackState.STATE_PAUSED,
                                position, mediaPlaying ? 1.0f : 0.0f)
                        .build());
            } else {
                mediaSession.setMetadata(null);
                mediaSession.setPlaybackState(new PlaybackState.Builder()
                        .setState(PlaybackState.STATE_NONE, 0, 0.0f).build());
            }
        }
        if (!destroyed) {
            getSystemService(NotificationManager.class).notify(NOTIFICATION_ID,
                    notification(notificationState.isEmpty() ? "后台服务运行中" : notificationState));
        }
        // 播放焦点由 WebView/Chromium 统一申请和释放，原生不再重复申请，避免自我丢焦暂停。
        updateWakeLocks();
        if (wasPlaying != mediaPlaying) {
            if (shouldWatch()) scheduleWatchdog(2);
            else cancelWatchdog();
        }
    }

    /** 防御性处理系统前台服务超时；specialUse 正常不受 dataSync 的 6 小时限制。 */
    @Override public void onTimeout(int startId, int fgsType) {
        Log.w(TAG, "系统要求前台服务超时停止：type=" + fgsType);
        stopSelf();
    }

    private void logPreviousExit() {
        try {
            ActivityManager manager = getSystemService(ActivityManager.class);
            for (ApplicationExitInfo info : manager.getHistoricalProcessExitReasons(getPackageName(), 0, 5)) {
                String description = info.getDescription();
                if (info.getReason() == ApplicationExitInfo.REASON_LOW_MEMORY
                        || (description != null && description.contains("MemoryLimiter"))) {
                    Log.w(TAG, "检测到历史内存退出：reason=" + info.getReason() + ", detail=" + description);
                }
            }
        } catch (Throwable error) {
            Log.d(TAG, "无法读取历史退出原因：" + error.getClass().getSimpleName());
        }
    }

    @Override public void onDestroy() {
        destroyed = true;
        mediaPlaying = false; backgroundDownloadActive = false;
        cancelWatchdog(); updateWakeLocks();
        synchronized (this) { generation++; running = false; restarting = false; }
        if (watchdog != null) watchdog.shutdownNow();
        try {
            if (Python.isStarted()) Python.getInstance().getModule("clouddisc_bootstrap").callAttr("stop");
        } catch (Throwable error) { Log.w(TAG, "停止 Python 服务时发生异常", error); }
        if (pythonExecutor != null) pythonExecutor.shutdown();
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        if (mediaSession != null) {
            mediaSession.setActive(false);
            mediaSession.release();
            mediaSession = null;
        }
        CloudDiscService service = activeService.get();
        if (service == this) activeService = new WeakReference<>(null);
        super.onDestroy();
    }

    @Override public IBinder onBind(Intent intent) { return null; }
}
