package com.clouddisc.android;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.net.Uri;
import android.os.Environment;
import android.provider.MediaStore;

import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.regex.Pattern;

/** 将应用曲库中的支持音频发布到公共 Music/CloudDisc，供系统媒体库和外部播放器发现。 */
public final class MediaStorePublisher {
    private static final String RELATIVE_PATH = Environment.DIRECTORY_MUSIC + "/CloudDisc/";
    private static final Set<String> AUDIO = new HashSet<>(Arrays.asList(
            "mp3", "flac", "wav", "m4a", "aac", "ogg", "opus", "wma"));
    private static final Set<String> UNSUPPORTED_AUDIO = new HashSet<>(Arrays.asList(
            "mflac", "mgg", "ncm", "kgm", "kgma", "kwm"));

    private MediaStorePublisher() { }

    public static boolean isSupportedAudio(String name) {
        return AUDIO.contains(extension(name));
    }

    private static String extension(String name) {
        String value = String.valueOf(name == null ? "" : name);
        int dot = value.lastIndexOf('.');
        return dot >= 0 && dot + 1 < value.length()
                ? value.substring(dot + 1).toLowerCase(Locale.ROOT) : "";
    }

    private static String mime(String name) {
        switch (extension(name)) {
            case "mp3": return "audio/mpeg";
            case "flac": return "audio/flac";
            case "wav": return "audio/x-wav";
            case "m4a": return "audio/mp4";
            case "aac": return "audio/aac";
            case "ogg":
            case "opus": return "audio/ogg";
            case "wma": return "audio/x-ms-wma";
            default: return "application/octet-stream";
        }
    }

    private static boolean within(File child, File parent) {
        String prefix = parent.getPath() + File.separator;
        return child.getPath().startsWith(prefix);
    }

    /** 只接受当前曲库目录内的文件，避免 WebView 把任意私有路径交给媒体库。 */
    public static JSONObject publish(Context context, String sourcePath) throws Exception {
        JSONObject result = new JSONObject();
        File source = new File(sourcePath == null ? "" : sourcePath).getCanonicalFile();
        File library = new File(CloudDiscService.getLibraryPath(context)).getCanonicalFile();
        if (!within(source, library)) throw new IOException("仅允许发布当前曲库目录内的音频");
        if (!source.isFile() || source.length() <= 0) throw new IOException("音频文件不存在或为空");
        if (!isSupportedAudio(source.getName())) {
            throw new IOException("暂不支持 ." + extension(source.getName()) + " 格式，未发布到系统音乐库");
        }

        ContentResolver resolver = context.getContentResolver();
        Uri collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY);
        Uri item = findExisting(resolver, collection, source.getName());
        boolean reused = item != null;
        boolean inserted = false;
        try {
            if (item == null) {
                ContentValues values = new ContentValues();
                values.put(MediaStore.Audio.Media.DISPLAY_NAME, source.getName());
                values.put(MediaStore.Audio.Media.MIME_TYPE, mime(source.getName()));
                values.put(MediaStore.Audio.Media.RELATIVE_PATH, RELATIVE_PATH);
                values.put(MediaStore.Audio.Media.IS_PENDING, 1);
                item = resolver.insert(collection, values);
                if (item == null) throw new IOException("系统音乐库未接受该音频");
                inserted = true;
            }
            if (!reused || sizeOf(resolver, item) != source.length()) {
                copy(resolver, item, source);
            }
            ContentValues ready = new ContentValues();
            ready.put(MediaStore.Audio.Media.IS_PENDING, 0);
            ready.put(MediaStore.Audio.Media.SIZE, source.length());
            ready.put(MediaStore.Audio.Media.DATE_MODIFIED, source.lastModified() / 1000L);
            resolver.update(item, ready, null, null);
            int duplicatesRemoved = deleteDuplicatePublications(resolver, collection, source.getName(), item);
            result.put("ok", true);
            result.put("duplicatesRemoved", duplicatesRemoved);
            result.put("uri", item.toString());
            result.put("name", source.getName());
            result.put("bytes", source.length());
            result.put("existing", reused);
            result.put("publicDirectory", "Music/CloudDisc");
            return result;
        } catch (Exception error) {
            if (inserted && item != null) {
                try { resolver.delete(item, null, null); } catch (Exception ignored) { }
            }
            throw error;
        }
    }

    private static boolean samePublication(String sourceName, String candidate) {
        if (sourceName.equals(candidate) || (sourceName + ".m4a").equals(candidate)) return true;
        // Android 可能把 name.aac 转为 name.aac.m4a，冲突副本则变为 name.aac (1).m4a。
        if (candidate == null) return false;
        String ext = extension(sourceName);
        String stem = ext.isEmpty() ? sourceName : sourceName.substring(0, sourceName.length() - ext.length() - 1);
        return candidate.matches(Pattern.quote(sourceName) + " \\(\\d+\\)(\\.m4a)?")
                || (!ext.isEmpty() && candidate.matches(Pattern.quote(stem) + " \\(\\d+\\)\\." + Pattern.quote(ext)));
    }

    private static Uri findExisting(ContentResolver resolver, Uri collection, String displayName) {
        String[] projection = {MediaStore.Audio.Media._ID, MediaStore.Audio.Media.DISPLAY_NAME};
        String selection = MediaStore.Audio.Media.RELATIVE_PATH + "=?";
        try (Cursor cursor = resolver.query(collection, projection, selection,
                new String[]{RELATIVE_PATH}, MediaStore.Audio.Media._ID + " ASC")) {
            while (cursor != null && cursor.moveToNext()) {
                if (samePublication(displayName, cursor.getString(1))) {
                    return Uri.withAppendedPath(collection, cursor.getString(0));
                }
            }
        } catch (Exception ignored) { }
        return null;
    }

    private static int deleteDuplicatePublications(ContentResolver resolver, Uri collection,
                                                    String sourceName, Uri keep) {
        String[] projection = {MediaStore.Audio.Media._ID, MediaStore.Audio.Media.DISPLAY_NAME};
        String selection = MediaStore.Audio.Media.RELATIVE_PATH + "=?";
        String keepId = keep == null ? "" : keep.getLastPathSegment();
        int removed = 0;
        try (Cursor cursor = resolver.query(collection, projection, selection,
                new String[]{RELATIVE_PATH}, MediaStore.Audio.Media._ID + " ASC")) {
            List<Uri> duplicates = new ArrayList<>();
            while (cursor != null && cursor.moveToNext()) {
                String id = cursor.getString(0);
                if (!id.equals(keepId) && samePublication(sourceName, cursor.getString(1))) {
                    duplicates.add(Uri.withAppendedPath(collection, id));
                }
            }
            for (Uri duplicate : duplicates) removed += Math.max(0, resolver.delete(duplicate, null, null));
        } catch (Exception ignored) { }
        return removed;
    }

    private static long sizeOf(ContentResolver resolver, Uri item) {
        String[] projection = {MediaStore.Audio.Media.SIZE};
        try (Cursor cursor = resolver.query(item, projection, null, null, null)) {
            if (cursor != null && cursor.moveToFirst()) return cursor.getLong(0);
        } catch (Exception ignored) { }
        return -1;
    }

    private static void copy(ContentResolver resolver, Uri item, File source) throws IOException {
        try (InputStream input = new FileInputStream(source);
             OutputStream output = resolver.openOutputStream(item, "w")) {
            if (output == null) throw new IOException("无法写入系统音乐库");
            byte[] buffer = new byte[256 * 1024];
            int count;
            while ((count = input.read(buffer)) >= 0) {
                if (count > 0) output.write(buffer, 0, count);
            }
            output.flush();
        }
    }

    /** 曲库彻底删除：只删当前曲库内目标文件，以及本应用发布的同名公共副本。 */
    public static JSONObject delete(Context context, String sourcePath) throws Exception {
        JSONObject result = new JSONObject();
        File source = new File(sourcePath == null ? "" : sourcePath).getCanonicalFile();
        File library = new File(CloudDiscService.getLibraryPath(context)).getCanonicalFile();
        if (!within(source, library)) throw new IOException("仅允许删除当前曲库目录内的音频");
        if (!isSupportedAudio(source.getName())) throw new IOException("该格式不在可删除曲库范围内");

        boolean privateExisted = source.isFile();
        if (privateExisted && !source.delete()) throw new IOException("应用曲库音频删除失败");

        int publicDeleted = 0;
        int foreignSkipped = 0;
        String failure = "";
        ContentResolver resolver = context.getContentResolver();
        Uri collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY);
        String[] projection = {MediaStore.Audio.Media._ID, MediaStore.Audio.Media.DISPLAY_NAME,
                MediaStore.Audio.Media.OWNER_PACKAGE_NAME};
        String selection = MediaStore.Audio.Media.RELATIVE_PATH + "=?";
        List<Uri> matches = new ArrayList<>();
        try (Cursor cursor = resolver.query(collection, projection, selection,
                new String[]{RELATIVE_PATH}, MediaStore.Audio.Media._ID + " ASC")) {
            while (cursor != null && cursor.moveToNext()) {
                if (!samePublication(source.getName(), cursor.getString(1))) continue;
                if (!context.getPackageName().equals(cursor.getString(2))) {
                    foreignSkipped++;
                    continue;
                }
                matches.add(Uri.withAppendedPath(collection, cursor.getString(0)));
            }
        } catch (Exception error) {
            failure = String.valueOf(error.getMessage());
        }
        for (Uri item : matches) {
            try { publicDeleted += Math.max(0, resolver.delete(item, null, null)); }
            catch (Exception error) { failure = String.valueOf(error.getMessage()); }
        }
        result.put("ok", failure.isEmpty());
        result.put("name", source.getName());
        result.put("privateExisted", privateExisted);
        result.put("privateDeleted", privateExisted);
        result.put("publicDeleted", publicDeleted);
        result.put("foreignSkipped", foreignSkipped);
        result.put("error", failure);
        return result;
    }

    private static void collectLibraryFiles(File directory, List<File> output) {
        File[] children = directory.listFiles();
        if (children == null) return;
        Arrays.sort(children, (a, b) -> a.getName().compareToIgnoreCase(b.getName()));
        for (File child : children) {
            if (child.isDirectory()) collectLibraryFiles(child, output);
            else if (child.isFile()) output.add(child);
        }
    }

    /** 升级后递归补发布既有曲库；同目录同大小文件跳过，不重复复制。 */
    public static JSONObject publishExistingLibrary(Context context) {
        JSONObject summary = new JSONObject();
        int published = 0, existing = 0, unsupported = 0, errors = 0, duplicatesRemoved = 0;
        File root = new File(CloudDiscService.getLibraryPath(context));
        List<File> files = new ArrayList<>();
        collectLibraryFiles(root, files);
        for (File file : files) {
            String ext = extension(file.getName());
            if (!AUDIO.contains(ext)) {
                if (UNSUPPORTED_AUDIO.contains(ext)) unsupported++;
                continue;
            }
            try {
                JSONObject item = publish(context, file.getAbsolutePath());
                if (item.optBoolean("existing")) existing++; else published++;
                duplicatesRemoved += item.optInt("duplicatesRemoved");
            } catch (Exception error) {
                errors++;
            }
        }
        try {
            summary.put("ok", errors == 0);
            summary.put("published", published);
            summary.put("existing", existing);
            summary.put("unsupported", unsupported);
            summary.put("duplicatesRemoved", duplicatesRemoved);
            summary.put("errors", errors);
            summary.put("publicDirectory", "Music/CloudDisc");
        } catch (Exception ignored) { }
        return summary;
    }
}
