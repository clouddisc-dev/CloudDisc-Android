package com.clouddisc.android;

import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStreamReader;
import java.io.RandomAccessFile;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** 原生设置、音源入口、日志与版本信息；敏感值不增加 HTTP 凭据路由。 */
public final class SettingsActivity extends Activity {
    private static final int RUNTIME_PERMISSIONS = 18767;
    private static final int BG = Color.rgb(17, 19, 28);
    private static final int CARD = Color.argb(76, 255, 255, 255);
    private static final int FIELD = Color.argb(68, 255, 255, 255);
    private static final int INK = Color.rgb(248, 246, 255);
    private static final int SUB = Color.rgb(187, 185, 204);
    private static final int ACCENT = Color.rgb(242, 182, 109);
    private static final int LINE = Color.argb(52, 255, 255, 255);

    private final ExecutorService io = Executors.newSingleThreadExecutor();
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final AtomicBoolean logReading = new AtomicBoolean(false);
    private final AtomicBoolean accountHealthReading = new AtomicBoolean(false);
    private EditText bduss;
    private EditText stoken;
    private EditText libraryPath;
    private TextView state;
    private TextView accountState;
    private TextView operation;
    private TextView systemOperation;
    private TextView batteryState;
    private TextView logView;
    private TextView aboutView;
    private Button save;

    private final Runnable periodic = new Runnable() {
        @Override public void run() {
            refreshStatus();
            loadAccountStatus();
            loadLogs();
            handler.postDelayed(this, 2000);
        }
    };

    @Override protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(BG);
        getWindow().setNavigationBarColor(BG);
        getWindow().getDecorView().setSystemUiVisibility(0);
        int pad = dp(16);
        LinearLayout content = new LinearLayout(this);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(pad, pad, pad, pad);
        content.setBackground(pageBackground());

        LinearLayout heading = new LinearLayout(this);
        heading.setOrientation(LinearLayout.HORIZONTAL);
        heading.setGravity(Gravity.CENTER_VERTICAL);
        Button back = button("‹");
        back.setOnClickListener(v -> finish());
        heading.addView(back, new LinearLayout.LayoutParams(dp(56), dp(48)));
        TextView title = text("设置", 24, INK);
        title.setPadding(dp(12), 0, 0, 0);
        heading.addView(title);
        content.addView(heading, params(0, 14));

        LinearLayout sources = section("音源设置");
        sources.addView(text("管理外部音源的启停、导入配置、删除与内置音源恢复。搜索仍由 18765 内核统一处理。", 13, SUB), params(0, 10));
        Button manageSources = primaryButton("音源管理与导入配置");
        manageSources.setOnClickListener(v -> startActivity(new Intent(this, SourcesActivity.class)));
        sources.addView(manageSources, params(0, 0));
        content.addView(sources, params(0, 12));

        LinearLayout account = section("网盘账号");
        account.addView(text("BDUSS / STOKEN 仅保存在本应用私有目录。保存时同时配置个人网盘和群文件，输入框不会回填凭据。", 13, SUB), params(0, 10));
        accountState = text("正在读取已保存的凭据与连通状态…", 13, ACCENT);
        account.addView(accountState, params(0, 12));
        bduss = secretField("BDUSS（不会回显）");
        stoken = secretField("STOKEN（不会回显）");
        account.addView(bduss, params(0, 10));
        account.addView(stoken, params(0, 12));
        save = primaryButton("验证并保存网盘凭据");
        save.setOnClickListener(v -> importCredentials());
        account.addView(save, params(0, 8));
        Button logout = button("退出网盘并清除本机凭据");
        logout.setOnClickListener(v -> logoutCredentials());
        account.addView(logout, params(0, 8));
        operation = text("", 13, SUB);
        account.addView(operation, params(0, 0));
        content.addView(account, params(0, 12));

        LinearLayout library = section("下载与曲库");
        library.addView(text("默认曲库仍保存在应用专属目录；支持的音频会自动发布到公共 Music/CloudDisc 系统音乐库，供外部播放器发现，无需“所有文件访问”权限。自定义原始路径及切换不搬动旧文件的规则保持不变。", 13, SUB), params(0, 10));
        libraryPath = textField();
        libraryPath.setText(CloudDiscService.getLibraryPath(this));
        libraryPath.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        library.addView(libraryPath, params(0, 8));
        Button savePath = primaryButton("验证、保存曲库路径并应用");
        savePath.setOnClickListener(v -> saveLibraryPath());
        library.addView(savePath, params(0, 8));
        Button storage = button("公共曲库存储授权");
        storage.setOnClickListener(v -> openSharedStorageSettings());
        library.addView(storage, params(0, 8));
        Button defaultPath = button("恢复默认曲库路径");
        defaultPath.setOnClickListener(v -> libraryPath.setText(CloudDiscService.defaultLibrary(this).getAbsolutePath()));
        library.addView(defaultPath, params(0, 8));
        Button publishMedia = primaryButton("将现有曲库发布到系统音乐库");
        publishMedia.setOnClickListener(v -> publishExistingLibrary());
        library.addView(publishMedia, params(0, 0));
        content.addView(library, params(0, 12));

        LinearLayout background = section("后台与权限");
        state = text("", 14, INK);
        background.addView(state, params(0, 10));
        Button start = primaryButton("启动后台服务");
        start.setOnClickListener(v -> startBackend());
        background.addView(start, params(0, 8));
        Button stop = button("停止后台服务");
        stop.setOnClickListener(v -> {
            startService(new Intent(this, CloudDiscService.class).setAction(CloudDiscService.ACTION_STOP));
            systemOperation.setText("用户已停止；停止状态不会被看门狗或开机广播绕过");
        });
        background.addView(stop, params(0, 8));
        if (Build.VERSION.SDK_INT >= 33) {
            Button runtimePermissions = button("授予通知 / 本地网络权限");
            runtimePermissions.setOnClickListener(v -> requestRuntimePermissions());
            background.addView(runtimePermissions, params(0, 8));
        }
        Button battery = button("系统电池与后台运行设置");
        battery.setOnClickListener(v -> {
            try { startActivity(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)); }
            catch (Exception e) { toast("无法打开系统设置"); }
        });
        background.addView(battery, params(0, 8));
        batteryState = text("", 13, SUB);
        background.addView(batteryState, params(0, 8));
        systemOperation = text("", 13, SUB);
        background.addView(systemOperation, params(0, 0));
        content.addView(background, params(0, 12));

        LinearLayout advanced = section("高级工具");
        advanced.addView(text("运行日志每 2 秒刷新，显示最近 100 行。", 13, SUB), params(0, 10));
        logView = text("正在读取日志…", 11, Color.rgb(225, 218, 205));
        logView.setTypeface(Typeface.MONOSPACE);
        logView.setTextIsSelectable(true);
        logView.setBackground(round(Color.rgb(20, 18, 15), 10, 0));
        logView.setPadding(dp(12), dp(12), dp(12), dp(12));
        advanced.addView(logView, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(280)));
        Button refreshLogs = button("立即刷新日志");
        refreshLogs.setOnClickListener(v -> loadLogs());
        advanced.addView(refreshLogs, params(10, 0));
        content.addView(advanced, params(0, 12));

        LinearLayout about = section("关于云碟");
        aboutView = text("正在读取版本信息…", 13, INK);
        aboutView.setTextIsSelectable(true);
        aboutView.setLineSpacing(dp(3), 1.15f);
        about.addView(aboutView, params(0, 10));
        Button refreshAbout = button("刷新版本信息");
        refreshAbout.setOnClickListener(v -> {
            aboutView.setText("正在读取版本信息…");
            loadAbout();
        });
        about.addView(refreshAbout, params(0, 0));
        content.addView(about, params(0, 0));

        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        scroll.setBackground(pageBackground());
        scroll.setClipToPadding(true);
        scroll.setOnApplyWindowInsetsListener((view, insets) -> {
            android.graphics.Insets bars = insets.getInsets(
                    android.view.WindowInsets.Type.systemBars() | android.view.WindowInsets.Type.displayCutout());
            view.setPadding(0, bars.top, 0, bars.bottom);
            return insets;
        });
        scroll.addView(content, new ScrollView.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        setContentView(scroll);
        refreshStatus();
        loadAccountStatus();
        loadAbout();
    }

    private void startBackend() {
        if (!CloudDiscService.hasLocalNetworkAccess(this)) {
            systemOperation.setText("Android 17 需要本地网络权限；允许后会继续启动");
            requestRuntimePermissions();
            return;
        }
        CloudDiscService.start(this);
        systemOperation.setText("已请求启动后台服务");
    }

    private void requestRuntimePermissions() {
        List<String> needed = new ArrayList<>();
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission("android.permission.POST_NOTIFICATIONS")
                != PackageManager.PERMISSION_GRANTED) needed.add("android.permission.POST_NOTIFICATIONS");
        if (Build.VERSION.SDK_INT >= 37 && !CloudDiscService.hasLocalNetworkAccess(this))
            needed.add("android.permission.ACCESS_LOCAL_NETWORK");
        if (needed.isEmpty()) { toast("通知与本地网络权限均已允许"); return; }
        requestPermissions(needed.toArray(new String[0]), RUNTIME_PERMISSIONS);
    }

    @Override public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode != RUNTIME_PERMISSIONS) return;
        if (CloudDiscService.hasLocalNetworkAccess(this)) {
            CloudDiscService.start(this);
            systemOperation.setText("权限检查完成，已请求启动后台服务");
        } else {
            systemOperation.setText("本地网络权限未授予；内核保持等待，不会反复重启");
        }
        refreshStatus();
    }

    private void importCredentials() {
        final String b = bduss.getText().toString().trim();
        final String s = stoken.getText().toString().trim();
        if (b.length() < 30 || s.length() < 20) { toast("BDUSS 或 STOKEN 长度不足"); return; }
        save.setEnabled(false);
        operation.setText("正在验证并保存，请勿关闭应用…");
        io.execute(() -> {
            String message;
            try {
                PyObject result = Python.getInstance().getModule("clouddisc_bootstrap").callAttr("import_credentials", b, s);
                boolean ok = result.callAttr("get", "ok").toBoolean();
                boolean personal = result.callAttr("get", "personalOk").toBoolean();
                boolean group = result.callAttr("get", "groupOk").toBoolean();
                message = (ok ? "保存成功" : "部分配置失败") + "\n个人网盘：" + (personal ? "已验证连通" : "未通过") + "\n群文件：" + (group ? "已验证连通" : "未通过");
                if (!ok) message += "\n" + result.callAttr("get", "error").toString();
            } catch (Throwable error) { message = "保存失败：" + error.getClass().getSimpleName(); }
            bduss.post(() -> { bduss.setText(""); stoken.setText(""); });
            showResult(message);
        });
    }

    private void logoutCredentials() {
        io.execute(() -> {
            String message;
            try {
                PyObject result = Python.getInstance().getModule("clouddisc_bootstrap").callAttr("logout_credentials");
                message = result.callAttr("get", "ok").toBoolean() ? "已退出并清除本机网盘凭据" : "清理未全部完成：" + result.callAttr("get", "error").toString();
            } catch (Throwable error) { message = "清理失败：" + error.getClass().getSimpleName(); }
            showResult(message);
        });
    }

    private void saveLibraryPath() {
        final String raw = libraryPath.getText().toString().trim();
        if (!raw.startsWith("/") || raw.indexOf('\n') >= 0 || raw.indexOf('\r') >= 0 || raw.indexOf('\0') >= 0) {
            systemOperation.setText("曲库路径必须是单行绝对路径"); return;
        }
        final boolean wasStopped = CloudDiscService.isUserStopped(this);
        io.execute(() -> {
            String message = "";
            boolean success = false;
            try {
                File target = new File(raw).getCanonicalFile();
                boolean appPrivate = isWithin(target, CloudDiscService.defaultLibrary(this).getCanonicalFile());
                boolean shared = isWithin(target, new File("/storage/emulated/0/Music")) || isWithin(target, new File("/storage/emulated/0/Download"));
                if (!appPrivate && !shared) {
                    message = "仅允许默认应用目录的子目录，或公共 Music/Download 目录";
                } else if (shared && !Environment.isExternalStorageManager()) {
                    message = "公共曲库需要先授予“所有文件访问”权限，再重新保存";
                } else {
                    if (!target.isDirectory() && !target.mkdirs()) throw new IllegalStateException("无法创建目录");
                    File probe = new File(target, ".clouddisc-write-test");
                    try (FileOutputStream out = new FileOutputStream(probe)) { out.write(1); }
                    if (!probe.delete()) probe.deleteOnExit();
                    CloudDiscService.saveLibraryPath(getApplicationContext(), target.getAbsolutePath());
                    message = "曲库路径已保存：" + target.getAbsolutePath() + (wasStopped ? "\n后台当前为用户停止状态，下次启动后生效" : "\n正在重启内核应用新路径，已有文件不搬动");
                    success = true;
                }
            } catch (Throwable error) { message = "曲库路径不可用：" + error.getMessage(); }
            final String result = message;
            final boolean saved = success;
            final boolean applyNow = success && !wasStopped;
            runOnUiThread(() -> {
                if (isDestroyed()) return;
                systemOperation.setText(result);
                if (applyNow) CloudDiscService.restart(this);
                toast(saved ? "曲库路径已保存" : "曲库路径未保存");
            });
        });
    }

    private static boolean isWithin(File child, File parent) {
        String c = child.getAbsolutePath(), p = parent.getAbsolutePath();
        return c.equals(p) || c.startsWith(p.endsWith(File.separator) ? p : p + File.separator);
    }

    private void openSharedStorageSettings() {
        try {
            startActivity(new Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                    Uri.parse("package:" + getPackageName())));
        } catch (Exception error) {
            try { startActivity(new Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION)); }
            catch (Exception ignored) { toast("无法打开公共存储授权页"); }
        }
    }

    private boolean hasSavedCredential(File file) {
        try {
            if (!file.isFile()) return false;
            String json = new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8);
            return !jsonString(json, "bduss").trim().isEmpty();
        } catch (Exception ignored) { return false; }
    }

    private boolean hasSavedCredential() {
        File root = new File(getFilesDir(), "YunDieMusic");
        return hasSavedCredential(new File(root, "core_config/pcs_config.json"))
                || hasSavedCredential(new File(root, "bdp_config/config.json"));
    }

    private static boolean jsonBoolean(String json, String key, boolean fallback) {
        if (json == null) return fallback;
        Matcher matcher = Pattern.compile("\\\"" + Pattern.quote(key) + "\\\"\\s*:\\s*(true|false)").matcher(json);
        return matcher.find() ? Boolean.parseBoolean(matcher.group(1)) : fallback;
    }

    /** 设置页持续从健康接口恢复状态；不回显、不读取到界面上展示任何凭据原文。 */
    private void loadAccountStatus() {
        if (accountState == null || !accountHealthReading.compareAndSet(false, true)) return;
        io.execute(() -> {
            boolean reachable = false, personal = false, group = false;
            String groupError = "";
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(BuildConfig.API_BASE + "/api/health").openConnection();
                connection.setConnectTimeout(1200);
                connection.setReadTimeout(1800);
                BufferedReader reader = new BufferedReader(new InputStreamReader(connection.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder body = new StringBuilder(); String line;
                while ((line = reader.readLine()) != null) body.append(line);
                reader.close();
                String json = body.toString();
                reachable = connection.getResponseCode() == 200 && jsonBoolean(json, "ok", false);
                personal = jsonBoolean(json, "loggedIn", false);
                group = jsonBoolean(json, "groupReady", false);
                groupError = jsonString(json, "groupError");
            } catch (Throwable ignored) { }
            finally { if (connection != null) connection.disconnect(); }
            boolean saved = hasSavedCredential();
            String message;
            if (reachable) {
                StringBuilder value = new StringBuilder("凭据状态：").append(saved ? "已保存（输入框不回填）" : "未检测到已保存凭据")
                        .append("\n个人网盘：").append(personal ? "已验证连通" : "未连接 / 验证未通过")
                        .append("\n群文件：").append(group ? "已验证连通" : "未连接 / 验证未通过");
                if (!group && groupError != null && !groupError.trim().isEmpty()) {
                    value.append("\n群文件状态：").append(groupError.length() > 120 ? groupError.substring(0, 120) : groupError);
                }
                if (saved && (!personal || !group)) value.append("\n可重新检查网络；需要更换凭据时再填写上方输入框。");
                message = value.toString();
            } else {
                message = saved ? "凭据状态：已保存（输入框不回填）\n核心暂未连接，正在自动刷新；不会要求重复填写。"
                        : "正在等待核心启动并读取凭据状态…";
            }
            final String display = message;
            runOnUiThread(() -> { if (!isDestroyed()) accountState.setText(display); });
            accountHealthReading.set(false);
        });
    }

    private void publishExistingLibrary() {
        systemOperation.setText("正在将支持的音频发布到系统音乐库…");
        io.execute(() -> {
            org.json.JSONObject result = MediaStorePublisher.publishExistingLibrary(this);
            String message = (result.optBoolean("ok") ? "系统音乐库发布完成" : "部分音频发布失败")
                    + "：新增/更新 " + result.optInt("published")
                    + "，已存在 " + result.optInt("existing")
                    + "，清理重复项 " + result.optInt("duplicatesRemoved")
                    + "，不支持格式 " + result.optInt("unsupported")
                    + "，失败 " + result.optInt("errors")
                    + "\n公共位置：Music/CloudDisc";
            runOnUiThread(() -> { if (!isDestroyed()) systemOperation.setText(message); });
        });
    }

    private void refreshStatus() {
        if (state == null) return;
        String local = Build.VERSION.SDK_INT >= 37
                ? "\n本地网络权限：" + (CloudDiscService.hasLocalNetworkAccess(this) ? "已允许" : "未允许（内核等待）") : "";
        state.setText("后台服务：" + (CloudDiscService.isRunning() ? "运行中" : "未运行")
                + "\n接口：127.0.0.1:18765" + local);
        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        String notifications = Build.VERSION.SDK_INT >= 33
                ? "\n通知权限：" + (checkSelfPermission("android.permission.POST_NOTIFICATIONS") == PackageManager.PERMISSION_GRANTED ? "已允许" : "未允许（接口仍可运行）") : "";
        batteryState.setText("系统忽略电池优化：" + (pm.isIgnoringBatteryOptimizations(getPackageName()) ? "已允许" : "未允许（可在系统设置中调整）")
                + notifications
                + "\n公共媒体库发布：无需所有文件访问权限"
                + "\n自定义公共原始路径授权：" + (Environment.isExternalStorageManager() ? "已允许" : "未允许（仅自定义路径需要）"));
    }

    private void loadAbout() {
        io.execute(() -> {
            String app = "未知";
            try {
                PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
                app = info.versionName + " (" + info.getLongVersionCode() + ")";
            } catch (PackageManager.NameNotFoundException ignored) { }
            String core = "未连接（核心启动后可刷新）";
            HttpURLConnection connection = null;
            try {
                connection = (HttpURLConnection) new URL(BuildConfig.API_BASE + "/api/health").openConnection();
                connection.setConnectTimeout(1600);
                connection.setReadTimeout(2200);
                BufferedReader reader = new BufferedReader(new InputStreamReader(connection.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder body = new StringBuilder(); String line;
                while ((line = reader.readLine()) != null) body.append(line);
                reader.close();
                String version = jsonString(body.toString(), "version");
                if (!version.isEmpty()) core = "v" + version;
            } catch (Throwable ignored) { }
            finally { if (connection != null) connection.disconnect(); }
            String engine = "等待核心自检";
            String python = "CPython 3.13";
            try {
                File report = new File(getFilesDir(), "YunDieMusic/android_engine.json");
                if (report.isFile()) {
                    String output = jsonString(new String(Files.readAllBytes(report.toPath()), StandardCharsets.UTF_8), "versionOutput");
                    Matcher matcher = Pattern.compile("v[0-9]+(?:\\.[0-9A-Za-z_-]+)+").matcher(output);
                    if (matcher.find()) engine = "BaiduPCS-Go " + matcher.group();
                }
                File runtime = new File(getFilesDir(), "YunDieMusic/android_runtime.json");
                if (runtime.isFile()) {
                    String value = jsonString(new String(Files.readAllBytes(runtime.toPath()), StandardCharsets.UTF_8), "python");
                    if (!value.isEmpty()) python = value.split(" ")[0];
                }
            } catch (Throwable ignored) { }
            String value = "APP 版本　" + app
                    + "\n云碟核心　" + core
                    + "\n网盘引擎　" + engine
                    + "\nPython　　" + python
                    + "\n构建 ABI　" + BuildConfig.BUILD_ABI
                    + "\n编译目标　Android 17（API " + getApplicationInfo().targetSdkVersion + "）"
                    + "\n当前设备　Android " + Build.VERSION.RELEASE + "（API " + Build.VERSION.SDK_INT + "）"
                    + "\n接口地址　127.0.0.1:18765";
            runOnUiThread(() -> { if (!isDestroyed()) aboutView.setText(value); });
        });
    }

    private static String jsonString(String json, String key) {
        if (json == null) return "";
        Matcher matcher = Pattern.compile("\\\"" + Pattern.quote(key) + "\\\"\\s*:\\s*\\\"((?:\\\\.|[^\\\"\\\\])*)\\\"").matcher(json);
        if (!matcher.find()) return "";
        return matcher.group(1).replace("\\n", " ").replace("\\\"", "\"").replace("\\\\", "\\");
    }

    private void loadLogs() {
        if (!logReading.compareAndSet(false, true)) return;
        io.execute(() -> {
            String value;
            try { value = readLogTail(); }
            catch (Throwable error) { value = "日志读取失败：" + error.getMessage(); }
            final String text = value;
            runOnUiThread(() -> { if (!isDestroyed()) logView.setText(text); });
            logReading.set(false);
        });
    }

    private String readLogTail() throws Exception {
        File file = new File(getFilesDir(), "YunDieMusic/logs/api.log");
        if (!file.isFile()) return "暂无日志；启动服务后会在这里显示。";
        try (RandomAccessFile input = new RandomAccessFile(file, "r")) {
            long length = input.length();
            if (length == 0) return "日志文件为空。";
            long start = Math.max(0, length - 262144);
            input.seek(start);
            byte[] bytes = new byte[(int) (length - start)];
            input.readFully(bytes);
            String value = new String(bytes, StandardCharsets.UTF_8);
            if (start > 0) {
                int newline = value.indexOf('\n');
                if (newline >= 0 && newline + 1 < value.length()) value = value.substring(newline + 1);
            }
            String[] lines = value.split("\\r?\\n");
            int from = Math.max(0, lines.length - 100);
            StringBuilder tail = new StringBuilder();
            for (int i = from; i < lines.length; i++) {
                if (tail.length() > 0) tail.append('\n');
                tail.append(lines[i]);
            }
            return tail.toString();
        }
    }

    private void showResult(String message) {
        runOnUiThread(() -> {
            if (isDestroyed()) return;
            save.setEnabled(true);
            operation.setText(message);
            loadAccountStatus();
            toast(message.split("\n")[0]);
        });
    }

    private GradientDrawable pageBackground() {
        GradientDrawable background = new GradientDrawable(GradientDrawable.Orientation.TL_BR,
                new int[]{Color.rgb(17, 19, 28), Color.rgb(30, 23, 39), Color.rgb(15, 30, 38)});
        background.setGradientType(GradientDrawable.LINEAR_GRADIENT);
        return background;
    }

    private LinearLayout section(String title) {
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setPadding(dp(14), dp(14), dp(14), dp(14));
        layout.setBackground(round(CARD, 22, LINE));
        layout.addView(text(title, 17, ACCENT), params(0, 10));
        return layout;
    }

    private GradientDrawable round(int color, int radius, int stroke) {
        GradientDrawable drawable = new GradientDrawable();
        drawable.setColor(color);
        drawable.setCornerRadius(dp(radius));
        if (stroke != 0) drawable.setStroke(dp(1), stroke);
        return drawable;
    }

    private TextView text(String value, int size, int color) {
        TextView view = new TextView(this); view.setText(value); view.setTextSize(size); view.setTextColor(color);
        view.setGravity(Gravity.START); view.setLineSpacing(0, 1.25f); return view;
    }

    private EditText textField() {
        EditText field = new EditText(this);
        field.setSingleLine(true); field.setTextSize(13); field.setTextColor(INK); field.setHintTextColor(SUB);
        field.setBackground(round(FIELD, 15, LINE)); field.setPadding(dp(12), 0, dp(12), 0);
        return field;
    }

    private EditText secretField(String hint) {
        EditText field = textField(); field.setHint(hint);
        field.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        field.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        return field;
    }

    private Button button(String label) {
        Button b = new Button(this); b.setText(label); b.setTextSize(13); b.setTextColor(ACCENT); b.setAllCaps(false);
        b.setGravity(Gravity.CENTER); b.setBackground(round(FIELD, 15, LINE)); b.setMinHeight(dp(46)); return b;
    }

    private Button primaryButton(String label) {
        Button b = button(label); b.setTextColor(Color.rgb(36, 28, 18)); b.setBackground(round(ACCENT, 15, 0)); return b;
    }

    private LinearLayout.LayoutParams params(int top, int bottom) {
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        p.setMargins(0, dp(top), 0, dp(bottom)); return p;
    }

    private void toast(String text) { Toast.makeText(this, text, Toast.LENGTH_LONG).show(); }
    private int dp(int value) { return Math.round(value * getResources().getDisplayMetrics().density); }
    @Override protected void onResume() { super.onResume(); handler.removeCallbacks(periodic); handler.post(periodic); }
    @Override protected void onPause() { handler.removeCallbacks(periodic); super.onPause(); }
    @Override protected void onDestroy() { handler.removeCallbacks(periodic); io.shutdownNow(); super.onDestroy(); }
}
