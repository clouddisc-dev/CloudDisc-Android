package com.clouddisc.android;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.ColorSpace;
import android.graphics.Matrix;
import android.graphics.Paint;
import android.graphics.Rect;
import android.media.ExifInterface;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.os.PowerManager;
import android.os.Environment;
import android.provider.Settings;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.graphics.drawable.GradientDrawable;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.IOException;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.Collections;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import org.json.JSONObject;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import java.lang.ref.WeakReference;

/** 搜索、任务、曲库与设置共用四页横滑主界面；原生桥只提供系统能力。 */
public final class MainActivity extends Activity {
    private static final int BG = Color.rgb(17, 19, 28);
    private static final int SUB = Color.rgb(187, 185, 204);
    private static final int REQUEST_BACKGROUND = 2501;
    private static final long MIN_SPLASH_MS = 250L;
    private static final String EXTRA_MEDIA_COMMAND = "media_command";
    private static WeakReference<MainActivity> activeActivity = new WeakReference<>(null);
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final ExecutorService bridgeExecutor = Executors.newSingleThreadExecutor();
    private WebView webView;
    private LinearLayout splashView;
    private TextView splashStatus;
    private Button splashRetry;
    private ImageView backgroundView;
    private View backgroundScrim;
    private final long splashStartedAt = SystemClock.elapsedRealtime();
    private boolean splashScheduled = false;
    private boolean loaded = false;
    private boolean checking = false;
    private boolean activityResumed = false;
    private int healthFailures = 0;
    private long healthWaitingSince = 0;
    private boolean pageReady = false;
    private String pendingMediaCommand = "";

    private final class AndroidBridge {
        @JavascriptInterface
        public void openSettings() {
            handler.post(() -> startActivity(new Intent(MainActivity.this, SettingsActivity.class)));
        }

        @JavascriptInterface
        public String publishDownload(String path) {
            try {
                return MediaStorePublisher.publish(MainActivity.this, path).toString();
            } catch (Exception error) {
                try { return new JSONObject().put("ok", false).put("error", error.getMessage()).toString(); }
                catch (Exception ignored) { return "{\"ok\":false}"; }
            }
        }

        @JavascriptInterface
        public String publishLibrary() {
            return MediaStorePublisher.publishExistingLibrary(MainActivity.this).toString();
        }

        @JavascriptInterface
        public String deleteLibraryAudio(String path) {
            try {
                return MediaStorePublisher.delete(MainActivity.this, path).toString();
            } catch (Exception error) {
                try { return new JSONObject().put("ok", false).put("error", error.getMessage()).toString(); }
                catch (Exception ignored) { return "{\"ok\":false}"; }
            }
        }

        @JavascriptInterface
        public String getSettingsSnapshot() {
            try {
                JSONObject out = new JSONObject();
                String version = getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
                PowerManager power = (PowerManager) getSystemService(POWER_SERVICE);
                out.put("ok", true).put("appVersion", version).put("abi", BuildConfig.BUILD_ABI)
                        .put("device", Build.MANUFACTURER + " " + Build.MODEL + " · Android " + Build.VERSION.RELEASE)
                        .put("libraryPath", CloudDiscService.getLibraryPath(MainActivity.this))
                        .put("defaultLibraryPath", new File(getExternalFilesDir(Environment.DIRECTORY_MUSIC), "云碟曲库").getAbsolutePath())
                        .put("credentialsSaved", savedCredentials())
                        .put("serviceRunning", CloudDiscService.isRunning())
                        .put("notificationsGranted", Build.VERSION.SDK_INT < 33 || checkSelfPermission("android.permission.POST_NOTIFICATIONS") == PackageManager.PERMISSION_GRANTED)
                        .put("localNetworkGranted", CloudDiscService.hasLocalNetworkAccess(MainActivity.this))
                        .put("batteryIgnored", power != null && power.isIgnoringBatteryOptimizations(getPackageName()))
                        .put("customBackground", backgroundFile().isFile());
                return out.toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String saveCredentials(String bduss, String stoken) {
            try {
                PyObject result = Python.getInstance().getModule("yd_netdisk")
                        .callAttr("import_credentials", bduss, stoken);
                return new JSONObject().put("ok", result.callAttr("get", "ok").toBoolean())
                        .put("personalOk", result.callAttr("get", "personalOk").toBoolean())
                        .put("groupOk", result.callAttr("get", "groupOk").toBoolean())
                        .put("error", stringField(result, "error")).toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String logoutCredentials() {
            try {
                PyObject result = Python.getInstance().getModule("yd_netdisk").callAttr("logout_credentials");
                return new JSONObject().put("ok", result.callAttr("get", "ok").toBoolean())
                        .put("error", stringField(result, "error")).toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String saveLibraryPath(String rawPath) {
            boolean wasStopped = CloudDiscService.isUserStopped(MainActivity.this);
            try {
                if (rawPath == null || rawPath.trim().isEmpty()) throw new IllegalArgumentException("请输入曲库路径");
                File target = new File(rawPath.trim()).getCanonicalFile();
                File dataRoot = new File(getFilesDir(), "YunDieMusic").getCanonicalFile();
                if (within(target, dataRoot)) throw new IOException("曲库路径不能指向应用内部配置目录");
                if (!target.exists() && !target.mkdirs()) throw new IOException("目录不存在且创建失败");
                if (!target.isDirectory()) throw new IOException("目标不是目录");
                File probe = new File(target, ".clouddisc-write-test");
                try (FileOutputStream ignored = new FileOutputStream(probe)) { }
                if (!probe.delete()) throw new IOException("目录写入测试失败");
                CloudDiscService.saveLibraryPath(MainActivity.this, target.getAbsolutePath());
                if (!wasStopped) CloudDiscService.restart(MainActivity.this);
                return new JSONObject().put("ok", true).put("message", "曲库路径已保存：" + target.getAbsolutePath()
                        + (wasStopped ? "\n后台当前为手动停止状态；启动后使用新路径" : "\n后台重启中")).toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String startBackend() {
            try {
                if (!CloudDiscService.hasLocalNetworkAccess(MainActivity.this)) {
                    MainActivity.this.requestRuntimePermissions(true);
                    throw new IllegalStateException("请先允许本地网络权限");
                }
                CloudDiscService.start(MainActivity.this);
                return new JSONObject().put("ok", true).put("message", "后台服务启动中").toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String stopBackend() {
            try {
                startService(new Intent(MainActivity.this, CloudDiscService.class).setAction(CloudDiscService.ACTION_STOP));
                return new JSONObject().put("ok", true).put("message", "后台服务已停止").toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String requestRuntimePermissions() {
            try { handler.post(() -> MainActivity.this.requestRuntimePermissions(true)); return new JSONObject().put("ok", true).toString(); }
            catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String openBatterySettings() {
            try {
                PowerManager power = (PowerManager) getSystemService(POWER_SERVICE);
                handler.post(() -> {
                    if (power != null && !power.isIgnoringBatteryOptimizations(getPackageName())) {
                        startActivity(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:" + getPackageName())));
                    } else startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + getPackageName())));
                });
                return new JSONObject().put("ok", true).toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String openSharedStorage() {
            try { startActivity(new Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION)); return new JSONObject().put("ok", true).toString(); }
            catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String readLogs() {
            try {
                File file = new File(new File(getFilesDir(), "YunDieMusic"), "api.log");
                if (!file.exists()) return new JSONObject().put("ok", true).put("text", "暂无日志").toString();
                java.util.List<String> lines = Files.readAllLines(file.toPath(), StandardCharsets.UTF_8);
                int start = Math.max(0, lines.size() - 100);
                return new JSONObject().put("ok", true).put("text", String.join("\n", lines.subList(start, lines.size()))).toString();
            } catch (Exception error) { return bridgeError(error); }
        }

        @JavascriptInterface
        public String pickBackgroundImage() {
            handler.post(() -> {
                Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT)
                        .addCategory(Intent.CATEGORY_OPENABLE).setType("image/*");
                try { startActivityForResult(intent, REQUEST_BACKGROUND); }
                catch (Exception error) { toastBackgroundResult(false, "无法打开系统相册：" + error.getMessage()); }
            });
            return "{\"ok\":true}";
        }

        @JavascriptInterface
        public String resetBackgroundImage() {
            handler.post(() -> clearCustomBackground());
            return "{\"ok\":true}";
        }

        /** 耗时桥调用转到独立线程，完成后才把结果送回 WebView，避免阻塞转场。 */
        @JavascriptInterface
        public void callAsync(String name, String argsJson, String callbackId) {
            bridgeExecutor.execute(() -> {
                String result;
                try {
                    org.json.JSONArray a = new org.json.JSONArray(argsJson == null ? "[]" : argsJson);
                    switch (name) {
                        case "getSettingsSnapshot": result = getSettingsSnapshot(); break;
                        case "readLogs": result = readLogs(); break;
                        case "saveCredentials": result = saveCredentials(a.getString(0), a.getString(1)); break;
                        case "logoutCredentials": result = logoutCredentials(); break;
                        case "saveLibraryPath": result = saveLibraryPath(a.getString(0)); break;
                        case "publishLibrary": result = publishLibrary(); break;
                        case "startBackend": result = startBackend(); break;
                        case "stopBackend": result = stopBackend(); break;
                        case "requestRuntimePermissions": result = requestRuntimePermissions(); break;
                        case "openBatterySettings": result = openBatterySettings(); break;
                        case "openSharedStorage": result = openSharedStorage(); break;
                        default: result = new JSONObject().put("ok", false).put("error", "不支持异步调用 " + name).toString();
                    }
                } catch (Exception error) { result = bridgeError(error); }
                final String callbackResult = result;
                handler.post(() -> {
                    if (webView == null || isDestroyed()) return;
                    String script = "window.CloudDiscNativeCallback&&CloudDiscNativeCallback("
                            + JSONObject.quote(callbackId) + "," + callbackResult + ")";
                    webView.evaluateJavascript(script, null);
                });
            });
        }

        @JavascriptInterface
        public void updateMediaNotification(String state) {
            CloudDiscService.updateMediaState(state);
        }
    }

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        activeActivity = new WeakReference<>(this);
        pendingMediaCommand = getIntent().getStringExtra(EXTRA_MEDIA_COMMAND) == null
                ? "" : getIntent().getStringExtra(EXTRA_MEDIA_COMMAND);
        getWindow().setStatusBarColor(BG);
        getWindow().setNavigationBarColor(BG);
        getWindow().getDecorView().setSystemUiVisibility(0);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        backgroundView = new ImageView(this);
        backgroundView.setScaleType(ImageView.ScaleType.CENTER_CROP);
        backgroundView.setImageAlpha(255);
        backgroundView.setColorFilter(null);
        backgroundView.setImageResource(R.drawable.forest_spirits_default);
        backgroundView.setVisibility(View.VISIBLE);
        root.addView(backgroundView, new FrameLayout.LayoutParams(-1, -1));
        backgroundScrim = new View(this);
        // 中部尽量还原原图，只在标题与底栏区域提供轻微明暗保护；不添加白色雾层。
        backgroundScrim.setBackground(new GradientDrawable(GradientDrawable.Orientation.TOP_BOTTOM,
                new int[]{Color.argb(36, 3, 5, 12), Color.argb(12, 3, 5, 12), Color.argb(52, 3, 5, 12)}));
        backgroundScrim.setVisibility(View.VISIBLE);
        root.addView(backgroundScrim, new FrameLayout.LayoutParams(-1, -1));

        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG);
        webView = new WebView(this);
        webView.setBackgroundColor(Color.TRANSPARENT);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMediaPlaybackRequiresUserGesture(false);
        webView.setWebChromeClient(new WebChromeClient());
        webView.addJavascriptInterface(new AndroidBridge(), "CloudDiscAndroid");
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, android.webkit.WebResourceRequest request) {
                Uri uri = request.getUrl();
                Uri base = Uri.parse(BuildConfig.API_BASE);
                return !(base.getScheme().equals(uri.getScheme())
                        && base.getHost().equals(uri.getHost()) && base.getPort() == uri.getPort());
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                pageReady = true;
                applyBackgroundCss();
                consumePendingMediaCommand();
                scheduleSplashDismiss();
            }
        });
        root.addView(webView, new FrameLayout.LayoutParams(-1, -1));

        splashView = new LinearLayout(this);
        splashView.setOrientation(LinearLayout.VERTICAL);
        splashView.setGravity(Gravity.CENTER);
        splashView.setPadding(dp(32), dp(32), dp(32), dp(32));
        splashView.setBackgroundColor(BG);
        splashView.setElevation(20f);
        ImageView logo = new ImageView(this);
        logo.setImageResource(R.drawable.ic_launcher);
        splashView.addView(logo, new LinearLayout.LayoutParams(dp(88), dp(88)));
        TextView title = new TextView(this);
        title.setText("云碟音乐");
        title.setTextColor(Color.WHITE);
        title.setTextSize(28);
        title.setGravity(Gravity.CENTER);
        title.setPadding(0, dp(24), 0, 0);
        splashView.addView(title, new LinearLayout.LayoutParams(-1, -2));
        TextView slogan = new TextView(this);
        slogan.setText("你的私人云端曲库");
        slogan.setTextColor(SUB);
        slogan.setTextSize(15);
        slogan.setGravity(Gravity.CENTER);
        slogan.setPadding(0, dp(7), 0, dp(30));
        splashView.addView(slogan, new LinearLayout.LayoutParams(-1, -2));
        splashStatus = new TextView(this);
        splashStatus.setText("正在准备音乐服务…");
        splashStatus.setTextColor(SUB);
        splashStatus.setTextSize(13);
        splashStatus.setGravity(Gravity.CENTER);
        splashView.addView(splashStatus, new LinearLayout.LayoutParams(-1, -2));
        splashRetry = new Button(this);
        splashRetry.setText("重试");
        splashRetry.setTextColor(Color.rgb(35, 25, 16));
        splashRetry.setTextSize(14);
        splashRetry.setAllCaps(false);
        android.graphics.drawable.GradientDrawable retryBg = new android.graphics.drawable.GradientDrawable();
        retryBg.setColor(Color.rgb(242, 182, 109));
        retryBg.setCornerRadius(dp(18));
        splashRetry.setBackground(retryBg);
        splashRetry.setVisibility(View.GONE);
        splashRetry.setOnClickListener(v -> retryStartup());
        LinearLayout.LayoutParams retryParams = new LinearLayout.LayoutParams(dp(156), dp(48));
        retryParams.topMargin = dp(24);
        splashView.addView(splashRetry, retryParams);
        root.addView(splashView, new FrameLayout.LayoutParams(-1, -1));
        setContentView(root);

        if (Build.VERSION.SDK_INT >= 29) root.post(() -> {
            int bottomBand = dp(120);
            root.setSystemGestureExclusionRects(Collections.singletonList(new Rect(
                    0, Math.max(0, root.getHeight() - bottomBand), root.getWidth(), root.getHeight())));
        });
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            android.graphics.Insets bars = insets.getInsets(
                    WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            v.setPadding(0, bars.top, 0, bars.bottom);
            return insets;
        });
        restoreCustomBackground();
        CloudDiscService.start(this);
        requestRuntimePermissions(false);
        checkHealth();
    }

    static void dispatchMediaCommand(android.content.Context context, String command) {
        MainActivity activity = activeActivity.get();
        if (activity != null && !activity.isDestroyed()) {
            activity.handler.post(() -> {
                activity.pendingMediaCommand = command;
                activity.consumePendingMediaCommand();
            });
        } else {
            Intent intent = new Intent(context, MainActivity.class)
                    .putExtra(EXTRA_MEDIA_COMMAND, command)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP);
            context.startActivity(intent);
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        String command = intent.getStringExtra(EXTRA_MEDIA_COMMAND);
        if (command != null && !command.isEmpty()) {
            pendingMediaCommand = command;
            consumePendingMediaCommand();
        }
    }

    private void consumePendingMediaCommand() {
        if (!pageReady || webView == null || pendingMediaCommand.isEmpty()) return;
        String command = pendingMediaCommand;
        pendingMediaCommand = "";
        String script;
        switch (command) {
            case "play": script = "if(audioEl().paused)togglePlayback()"; break;
            case "pause": script = "if(!audioEl().paused)togglePlayback()"; break;
            case "previous": script = "stepPlayer(-1)"; break;
            case "next": script = "stepPlayer(1)"; break;
            default: script = "togglePlayback()"; break;
        }
        webView.evaluateJavascript(script, null);
    }

    private static boolean within(File file, File directory) {
        return file.equals(directory) || file.toPath().startsWith(directory.toPath());
    }

    private static String stringField(PyObject object, String key) {
        try {
            PyObject value = object.callAttr("get", key);
            if (value == null) return "";
            String text = value.toString();
            return "None".equals(text) ? "" : text;
        } catch (Exception ignored) { return ""; }
    }

    private static String bridgeError(Exception error) {
        try { return new JSONObject().put("ok", false).put("error", String.valueOf(error.getMessage())).toString(); }
        catch (Exception ignored) { return "{\"ok\":false}"; }
    }

    private boolean savedCredentials() {
        return !readCredentialField("core_config/pcs_config.json", "bduss").isEmpty()
                || !readCredentialField("bdp_config/config.json", "bduss").isEmpty();
    }

    private String readCredentialField(String name, String key) {
        try {
            File file = new File(new File(getFilesDir(), "YunDieMusic"), name);
            if (!file.exists()) return "";
            String json = new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8);
            Matcher matcher = Pattern.compile("\\\"" + key + "\\\"\\s*:\\s*\\\"([^\\\"]*)\\\"").matcher(json);
            return matcher.find() ? matcher.group(1).trim() : "";
        } catch (Exception ignored) { return ""; }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private File backgroundFile() {
        File lossless = new File(getFilesDir(), "app_background.png");
        return lossless.isFile() ? lossless : new File(getFilesDir(), "app_background.jpg");
    }

    private File losslessBackgroundFile() { return new File(getFilesDir(), "app_background.png"); }
    private File legacyBackgroundFile() { return new File(getFilesDir(), "app_background.jpg"); }

    private void scheduleSplashDismiss() {
        if (!pageReady || splashView == null || splashView.getVisibility() == View.GONE || splashScheduled) return;
        splashScheduled = true;
        long delay = Math.max(0L, MIN_SPLASH_MS - (SystemClock.elapsedRealtime() - splashStartedAt));
        splashStatus.setText("一切就绪");
        handler.postDelayed(() -> {
            if (splashView == null || isDestroyed()) return;
            splashView.animate().alpha(0f).setDuration(280L).withEndAction(() -> {
                if (splashView != null) splashView.setVisibility(View.GONE);
            }).start();
        }, delay);
    }

    private void retryStartup() {
        splashRetry.setVisibility(View.GONE);
        splashStatus.setText("正在重新准备音乐服务…");
        healthFailures = 0;
        healthWaitingSince = 0;
        if (!CloudDiscService.hasLocalNetworkAccess(this)) requestRuntimePermissions(true);
        else {
            CloudDiscService.start(this);
            checkHealth();
        }
    }

    private void applyBackgroundCss() {
        if (webView == null || !pageReady) return;
        // 默认插画和相册图都需要透明 WebView，但只有真实相册文件才是“自定义背景”。
        boolean showingImage = backgroundView != null && backgroundView.getVisibility() == View.VISIBLE;
        boolean custom = backgroundFile().isFile();
        webView.evaluateJavascript("document.documentElement.classList.toggle('custom-bg'," + showingImage + ");"
                + "window.CloudDiscBackgroundState&&CloudDiscBackgroundState(" + custom + ")", null);
    }

    private void showDefaultBackground() {
        if (backgroundView == null) return;
        backgroundView.setImageResource(R.drawable.forest_spirits_default);
        backgroundView.setVisibility(View.VISIBLE);
        backgroundScrim.setVisibility(View.VISIBLE);
        applyBackgroundCss();
    }

    private void toastBackgroundResult(boolean custom, String message) {
        if (webView == null || !pageReady) return;
        String script = "window.CloudDiscBackgroundChanged&&CloudDiscBackgroundChanged("
                + custom + "," + JSONObject.quote(message) + ")";
        webView.evaluateJavascript(script, null);
    }

    private void restoreCustomBackground() {
        File file = backgroundFile();
        if (!file.isFile()) {
            showDefaultBackground();
            return;
        }
        bridgeExecutor.execute(() -> {
            try {
                BitmapFactory.Options options = new BitmapFactory.Options();
                options.inPreferredConfig = Bitmap.Config.ARGB_8888;
                options.inPreferredColorSpace = ColorSpace.get(ColorSpace.Named.SRGB);
                options.inDither = true;
                Bitmap bitmap = BitmapFactory.decodeFile(file.getAbsolutePath(), options);
                if (bitmap == null) throw new IOException("背景图片读取失败");
                handler.post(() -> {
                    backgroundView.setImageBitmap(bitmap);
                    backgroundView.setVisibility(View.VISIBLE);
                    backgroundScrim.setVisibility(View.VISIBLE);
                    applyBackgroundCss();
                });
            } catch (Exception error) {
                handler.post(() -> clearCustomBackground());
            }
        });
    }

    private void clearCustomBackground() {
        File lossless = losslessBackgroundFile();
        File legacy = legacyBackgroundFile();
        if ((lossless.exists() && !lossless.delete()) || (legacy.exists() && !legacy.delete())) {
            toastBackgroundResult(false, "默认背景恢复失败，请重试");
            return;
        }
        showDefaultBackground();
        toastBackgroundResult(false, "已恢复默认森林小精灵背景");
    }

    private void importCustomBackground(Uri uri) {
        toastBackgroundResult(backgroundFile().isFile(), "正在处理背景图片…");
        bridgeExecutor.execute(() -> {
            File temp = new File(getCacheDir(), "background_import.png");
            Bitmap bitmap = null;
            try {
                BitmapFactory.Options bounds = new BitmapFactory.Options();
                bounds.inJustDecodeBounds = true;
                try (InputStream in = getContentResolver().openInputStream(uri)) {
                    BitmapFactory.decodeStream(in, null, bounds);
                }
                if (bounds.outWidth <= 0 || bounds.outHeight <= 0) throw new IOException("不是有效图片");
                int longest = Math.max(bounds.outWidth, bounds.outHeight);
                int sample = 1;
                // 先整数采样控制峰值内存，再按目标尺寸双线性缩放，避免直接丢掉一半细节。
                while (longest / (sample * 2) >= 2560) sample *= 2;
                BitmapFactory.Options options = new BitmapFactory.Options();
                options.inSampleSize = sample;
                options.inPreferredConfig = Bitmap.Config.ARGB_8888;
                options.inPreferredColorSpace = ColorSpace.get(ColorSpace.Named.SRGB);
                options.inDither = true;
                try (InputStream in = getContentResolver().openInputStream(uri)) {
                    bitmap = BitmapFactory.decodeStream(in, null, options);
                }
                if (bitmap == null) throw new IOException("图片解码失败");
                int orientation = ExifInterface.ORIENTATION_NORMAL;
                try (InputStream in = getContentResolver().openInputStream(uri)) {
                    orientation = new ExifInterface(in).getAttributeInt(
                            ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL);
                }
                Matrix matrix = new Matrix();
                if (orientation == ExifInterface.ORIENTATION_ROTATE_90) matrix.postRotate(90);
                else if (orientation == ExifInterface.ORIENTATION_ROTATE_180) matrix.postRotate(180);
                else if (orientation == ExifInterface.ORIENTATION_ROTATE_270) matrix.postRotate(270);
                else if (orientation == ExifInterface.ORIENTATION_FLIP_HORIZONTAL) matrix.postScale(-1, 1);
                else if (orientation == ExifInterface.ORIENTATION_FLIP_VERTICAL) matrix.postScale(1, -1);
                if (!matrix.isIdentity()) {
                    Bitmap rotated = Bitmap.createBitmap(bitmap, 0, 0, bitmap.getWidth(), bitmap.getHeight(), matrix, true);
                    if (rotated != bitmap) bitmap.recycle();
                    bitmap = rotated;
                }
                int decodedLongest = Math.max(bitmap.getWidth(), bitmap.getHeight());
                if (decodedLongest > 2560) {
                    float scale = 2560f / decodedLongest;
                    int width = Math.max(1, Math.round(bitmap.getWidth() * scale));
                    int height = Math.max(1, Math.round(bitmap.getHeight() * scale));
                    Bitmap scaled = Bitmap.createScaledBitmap(bitmap, width, height, true);
                    if (scaled != bitmap) bitmap.recycle();
                    bitmap = scaled;
                }
                Bitmap flattened = Bitmap.createBitmap(bitmap.getWidth(), bitmap.getHeight(), Bitmap.Config.ARGB_8888);
                Canvas canvas = new Canvas(flattened);
                canvas.drawColor(BG);
                Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.FILTER_BITMAP_FLAG | Paint.DITHER_FLAG);
                canvas.drawBitmap(bitmap, 0, 0, paint);
                bitmap.recycle();
                bitmap = flattened;
                try (FileOutputStream out = new FileOutputStream(temp)) {
                    // PNG 无损保存，避免 JPEG 色度抽样和重复压缩引起色淡、色带与细节损失。
                    if (!bitmap.compress(Bitmap.CompressFormat.PNG, 100, out)) throw new IOException("图片保存失败");
                }
                File target = losslessBackgroundFile();
                File legacy = legacyBackgroundFile();
                if (target.exists() && !target.delete()) throw new IOException("旧背景替换失败");
                if (legacy.exists() && !legacy.delete()) throw new IOException("旧背景替换失败");
                if (!temp.renameTo(target)) throw new IOException("背景持久化失败");
                final Bitmap selected = bitmap;
                handler.post(() -> {
                    backgroundView.setImageBitmap(selected);
                    backgroundView.setVisibility(View.VISIBLE);
                    backgroundScrim.setVisibility(View.VISIBLE);
                    applyBackgroundCss();
                    toastBackgroundResult(true, "原彩背景已无损保存，重启后仍会生效");
                });
            } catch (Exception error) {
                if (bitmap != null && !bitmap.isRecycled()) bitmap.recycle();
                if (temp.exists()) temp.delete();
                handler.post(() -> toastBackgroundResult(backgroundFile().isFile(),
                        "背景设置失败：" + error.getMessage()));
            }
        });
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQUEST_BACKGROUND || resultCode != RESULT_OK || data == null || data.getData() == null) return;
        Uri uri = data.getData();
        try {
            getContentResolver().takePersistableUriPermission(uri,
                    data.getFlags() & Intent.FLAG_GRANT_READ_URI_PERMISSION);
        } catch (Exception ignored) {
            // 图片会复制到应用私有目录，不依赖相册授权长期有效。
        }
        importCustomBackground(uri);
    }

    private void requestRuntimePermissions(boolean explicitRetry) {
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{android.Manifest.permission.POST_NOTIFICATIONS}, 18765);
        } else if (Build.VERSION.SDK_INT >= 37 && !CloudDiscService.hasLocalNetworkAccess(this)) {
            requestPermissions(new String[]{"android.permission.ACCESS_LOCAL_NETWORK"}, 18767);
        } else if (explicitRetry) {
            splashStatus.setText("正在重新检查权限与音乐服务…");
            splashRetry.setVisibility(View.GONE);
            CloudDiscService.start(this);
            checkHealth();
        }
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        if (code == 18765 && Build.VERSION.SDK_INT >= 37) requestRuntimePermissions(false);
        CloudDiscService.start(this);
        checkHealth();
    }

    private void checkHealth() {
        if (checking || isFinishing() || !activityResumed) return;
        checking = true;
        new Thread(() -> {
            boolean ok = false;
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(BuildConfig.API_BASE + "/health").openConnection();
                connection.setConnectTimeout(1400);
                connection.setReadTimeout(1800);
                BufferedReader reader = new BufferedReader(new InputStreamReader(
                        connection.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder body = new StringBuilder();
                String line;
                while ((line = reader.readLine()) != null) body.append(line);
                reader.close();
                ok = connection.getResponseCode() == 200 && body.toString().replace(" ", "").contains("\"ok\":true");
            } catch (Throwable ignored) {
                // 启动阶段先保留中性页；连续失败超过阈值后才显示可重试错误。
            } finally {
                if (connection != null) connection.disconnect();
            }
            final boolean healthy = ok;
            handler.post(() -> {
                checking = false;
                if (isFinishing() || isDestroyed()) return;
                if (healthy) {
                    healthFailures = 0;
                    healthWaitingSince = 0;
                    splashRetry.setVisibility(View.GONE);
                    if (!loaded) {
                        splashStatus.setText("正在打开云碟音乐…");
                        loaded = true;
                        webView.loadUrl(BuildConfig.API_BASE + "/");
                    } else scheduleSplashDismiss();
                } else {
                    healthFailures++;
                    long now = SystemClock.elapsedRealtime();
                    if (healthWaitingSince == 0) healthWaitingSince = now;
                    if (splashView.getVisibility() == View.VISIBLE) {
                        if (!CloudDiscService.hasLocalNetworkAccess(this)) {
                            splashStatus.setText("需要本地网络权限才能启动音乐服务");
                            splashRetry.setVisibility(View.VISIBLE);
                        } else if (now - healthWaitingSince >= 12000) {
                            splashStatus.setText("音乐服务暂时未就绪，请重试");
                            splashRetry.setVisibility(View.VISIBLE);
                        } else splashStatus.setText("正在准备音乐服务…");
                    }
                    if (activityResumed && !CloudDiscService.isUserStopped(this)) {
                        long delay = Math.min(30000L, 350L * (1L << Math.min(7, healthFailures - 1)));
                        handler.postDelayed(this::checkHealth, delay);
                    }
                }
            });
        }, "clouddisc-main-health").start();
    }

    @Override
    protected void onResume() {
        super.onResume();
        activityResumed = true;
        CloudDiscService.start(this);
        CloudDiscService.setAppForeground(true);
        if (webView != null) {
            webView.onResume();
            webView.evaluateJavascript("window.CloudDiscSetVisible&&CloudDiscSetVisible(true)", null);
        }
        checkHealth();
    }

    @Override
    protected void onPause() {
        activityResumed = false;
        CloudDiscService.setAppForeground(false);
        if (webView != null) {
            final WebView view = webView;
            view.evaluateJavascript("window.CloudDiscSetVisible&&CloudDiscSetVisible(false)",
                    value -> { if (webView == view) view.onPause(); });
        }
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        handler.removeCallbacksAndMessages(null);
        bridgeExecutor.shutdownNow();
        CloudDiscService.clearMediaState();
        MainActivity current = activeActivity.get();
        if (current == this) activeActivity = new WeakReference<>(null);
        pageReady = false;
        if (webView != null) {
            webView.stopLoading();
            webView.destroy();
        }
        super.onDestroy();
    }
}
