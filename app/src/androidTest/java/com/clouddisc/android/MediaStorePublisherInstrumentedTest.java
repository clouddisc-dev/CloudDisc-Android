package com.clouddisc.android;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.provider.MediaStore;
import android.util.Log;

import org.json.JSONObject;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.io.File;
import java.io.FileInputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.List;
import java.util.regex.Pattern;

/** 无第三方依赖的 MediaStore 回归：先制造旧版重复项，再验证 2.0.1 归并。 */
public class MediaStorePublisherInstrumentedTest extends Instrumentation {
    private static final String RELATIVE_PATH = Environment.DIRECTORY_MUSIC + "/CloudDisc/";

    @Override public void onCreate(Bundle arguments) {
        super.onCreate(arguments);
        start();
    }

    @Override public void onStart() {
        super.onStart();
        new Thread(() -> {
            Bundle output = new Bundle();
            try {
                runAacRegression();
                runDeleteAndRecentRegression();
                output.putString("stream", "\nOK: AAC 去重回归通过；最近入库固定 6 首、仅删历史、曲库双副本彻底删除通过\n");
                finish(Activity.RESULT_OK, output);
            } catch (Throwable error) {
                StringWriter trace = new StringWriter();
                error.printStackTrace(new PrintWriter(trace));
                Log.e("CloudDiscTest", "AAC regression failed", error);
                output.putString("stream", "\nFAIL: " + error + "\n" + trace + "\n");
                finish(Activity.RESULT_CANCELED, output);
            }
        }, "clouddisc-aac-test").start();
    }

    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    private boolean same(String source, String candidate) {
        if (source.equals(candidate) || (source + ".m4a").equals(candidate)) return true;
        if (candidate == null) return false;
        int dot = source.lastIndexOf('.');
        String ext = dot >= 0 ? source.substring(dot + 1) : "";
        String stem = dot >= 0 ? source.substring(0, dot) : source;
        return candidate.matches(Pattern.quote(source) + " \\(\\d+\\)(\\.m4a)?")
                || (!ext.isEmpty() && candidate.matches(Pattern.quote(stem) + " \\(\\d+\\)\\." + Pattern.quote(ext)));
    }

    private int count(ContentResolver resolver, Uri collection, String source) {
        int count = 0;
        try (Cursor cursor = resolver.query(collection,
                new String[]{MediaStore.Audio.Media.DISPLAY_NAME},
                MediaStore.Audio.Media.RELATIVE_PATH + "=?", new String[]{RELATIVE_PATH}, null)) {
            while (cursor != null && cursor.moveToNext()) if (same(source, cursor.getString(0))) count++;
        }
        return count;
    }

    private void insertLegacyCopy(ContentResolver resolver, Uri collection, File source) throws Exception {
        ContentValues values = new ContentValues();
        values.put(MediaStore.Audio.Media.DISPLAY_NAME, source.getName());
        values.put(MediaStore.Audio.Media.MIME_TYPE, "audio/aac");
        values.put(MediaStore.Audio.Media.RELATIVE_PATH, RELATIVE_PATH);
        values.put(MediaStore.Audio.Media.IS_PENDING, 1);
        Uri item = resolver.insert(collection, values);
        check(item != null, "MediaStore 插入失败");
        try (InputStream input = new FileInputStream(source); OutputStream output = resolver.openOutputStream(item, "w")) {
            byte[] buffer = new byte[4096];
            int read;
            while ((read = input.read(buffer)) >= 0) if (read > 0) output.write(buffer, 0, read);
        }
        ContentValues ready = new ContentValues();
        ready.put(MediaStore.Audio.Media.IS_PENDING, 0);
        resolver.update(item, ready, null, null);
    }

    private void runAacRegression() throws Exception {
        Context context = getTargetContext();
        File library = new File(CloudDiscService.getLibraryPath(context));
        check(library.exists() || library.mkdirs(), "无法创建测试曲库");
        File source = new File(library, "云碟AAC去重测试_" + System.nanoTime() + ".aac");
        byte[] sample = new byte[8192];
        sample[0] = (byte) 0xFF; sample[1] = (byte) 0xF1; sample[2] = 0x50; sample[3] = 0x40;
        java.nio.file.Files.write(source.toPath(), sample);
        ContentResolver resolver = context.getContentResolver();
        Uri collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY);
        try {
            for (int i = 0; i < 3; i++) insertLegacyCopy(resolver, collection, source);
            check(count(resolver, collection, source.getName()) == 3, "旧版重复记录预置失败");
            JSONObject first = MediaStorePublisher.publish(context, source.getAbsolutePath());
            check(first.getBoolean("ok"), "首次修复发布失败");
            check(first.getInt("duplicatesRemoved") >= 2, "未清理至少 2 条重复记录");
            check(count(resolver, collection, source.getName()) == 1, "修复后不是 1 条记录");
            JSONObject second = MediaStorePublisher.publish(context, source.getAbsolutePath());
            check(second.getBoolean("existing"), "第二次发布未复用已有记录");
            check(second.getInt("duplicatesRemoved") == 0, "第二次仍出现重复清理");
            check(count(resolver, collection, source.getName()) == 1, "第二次发布后不是 1 条记录");
        } finally {
            try (Cursor cursor = resolver.query(collection,
                    new String[]{MediaStore.Audio.Media._ID, MediaStore.Audio.Media.DISPLAY_NAME},
                    MediaStore.Audio.Media.RELATIVE_PATH + "=?", new String[]{RELATIVE_PATH}, null)) {
                while (cursor != null && cursor.moveToNext()) {
                    if (same(source.getName(), cursor.getString(1))) {
                        resolver.delete(Uri.withAppendedPath(collection, cursor.getString(0)), null, null);
                    }
                }
            }
            source.delete();
        }
    }

    private void runDeleteAndRecentRegression() throws Exception {
        Context context = getTargetContext();
        File library = new File(CloudDiscService.getLibraryPath(context));
        check(library.exists() || library.mkdirs(), "无法创建删除测试曲库");
        File recentFile = new File(context.getFilesDir(), "YunDieMusic/recent_library.json");
        boolean recentExisted = recentFile.isFile();
        byte[] recentSnapshot = recentExisted ? Files.readAllBytes(recentFile.toPath()) : null;
        List<File> samples = new ArrayList<>();
        String stamp = String.valueOf(System.nanoTime());
        ContentResolver resolver = context.getContentResolver();
        Uri collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY);
        try {
            if (!Python.isStarted()) Python.start(new AndroidPlatform(context));
            PyObject api = Python.getInstance().getModule("yd_api");
            api.callAttr("__setattr__", "LIBRARY_DIR", api.callAttr("Path", library.getAbsolutePath()));
            api.callAttr("__setattr__", "RECENT_FILE", api.callAttr("Path", recentFile.getAbsolutePath()));
            for (int i = 1; i <= 7; i++) {
                File sample = new File(library, "云碟删除边界测试_" + i + "_" + stamp + ".mp3");
                byte[] audio = new byte[8192];
                audio[0] = 'I'; audio[1] = 'D'; audio[2] = 3;
                Files.write(sample.toPath(), audio);
                samples.add(sample);
                api.callAttr("record_recent", sample.getAbsolutePath());
            }
            PyObject recent = api.callAttr("list_recent");
            check(recent.callAttr("get", "count").toInt() == 6, "最近入库不是固定 6 首");
            List<PyObject> entries = recent.callAttr("get", "items").asList();
            String rendered = entries.toString();
            check(rendered.contains(samples.get(6).getName()), "第 7 首没有置顶");
            check(!rendered.contains(samples.get(0).getName()), "最早记录没有被淘汰");
            String newestId = entries.get(0).callAttr("get", "id").toString();
            PyObject removed = api.callAttr("delete_recent", newestId);
            check(removed.callAttr("get", "ok").toBoolean(), "最近入库历史删除失败");
            check(samples.get(6).isFile(), "仅删历史却删除了实际音频");

            File target = samples.get(5);
            JSONObject published = MediaStorePublisher.publish(context, target.getAbsolutePath());
            check(published.getBoolean("ok"), "删除测试样本发布失败");
            check(count(resolver, collection, target.getName()) == 1, "删除前公共副本不存在");
            JSONObject deleted = MediaStorePublisher.delete(context, target.getAbsolutePath());
            check(deleted.getBoolean("ok"), "曲库彻底删除返回失败");
            check(!target.exists(), "应用曲库实际音频未删除");
            check(count(resolver, collection, target.getName()) == 0, "公共 Music/CloudDisc 副本未删除");
        } finally {
            for (File sample : samples) {
                try { MediaStorePublisher.delete(context, sample.getAbsolutePath()); }
                catch (Throwable ignored) {
                    sample.delete();
                }
            }
            try {
                if (recentExisted) Files.write(recentFile.toPath(), recentSnapshot);
                else recentFile.delete();
            } catch (Throwable ignored) { }
        }
    }
}
