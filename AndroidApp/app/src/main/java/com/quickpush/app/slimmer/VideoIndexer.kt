package com.quickpush.app.slimmer

import android.content.ContentUris
import android.content.Context
import android.database.Cursor
import android.media.MediaExtractor
import android.media.MediaFormat
import android.media.MediaMetadataRetriever
import android.provider.MediaStore
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream

object VideoIndexer {
    private const val CACHE_FILE_NAME = "slimmer_probe_cache.json"
    private const val SLIMMER_DIR_PATH = "/storage/emulated/0/.quickpush_slimmer"
    const val INDEX_FILE_PATH = "$SLIMMER_DIR_PATH/index.json"

    private val PROJECTION = arrayOf(
        MediaStore.Video.Media._ID,
        MediaStore.Video.Media.DATA,
        MediaStore.Video.Media.DISPLAY_NAME,
        MediaStore.Video.Media.SIZE,
        MediaStore.Video.Media.DATE_TAKEN,
        MediaStore.Video.Media.DATE_ADDED,
        MediaStore.Video.Media.DATE_MODIFIED,
        MediaStore.Video.Media.DURATION,
        MediaStore.Video.Media.WIDTH,
        MediaStore.Video.Media.HEIGHT,
        MediaStore.Video.Media.ORIENTATION,
        MediaStore.Video.Media.MIME_TYPE,
        MediaStore.Video.Media.IS_FAVORITE
    )

    private data class ProbeResult(
        val videoMime: String? = null,
        val keyFrameRate: Double? = null,
        val colorTransfer: Int? = null,
        val colorStandard: Int? = null,
        val captureFps: Double? = null,
        val frameCount: Long? = null,
        val metaBitrate: Long? = null,
        val probeError: String? = null
    ) {
        fun toJson(): JSONObject = JSONObject().apply {
            if (videoMime != null) put("videoMime", videoMime) else put("videoMime", JSONObject.NULL)
            if (keyFrameRate != null) put("keyFrameRate", keyFrameRate) else put("keyFrameRate", JSONObject.NULL)
            if (colorTransfer != null) put("colorTransfer", colorTransfer) else put("colorTransfer", JSONObject.NULL)
            if (colorStandard != null) put("colorStandard", colorStandard) else put("colorStandard", JSONObject.NULL)
            if (captureFps != null) put("captureFps", captureFps) else put("captureFps", JSONObject.NULL)
            if (frameCount != null) put("frameCount", frameCount) else put("frameCount", JSONObject.NULL)
            if (metaBitrate != null) put("metaBitrate", metaBitrate) else put("metaBitrate", JSONObject.NULL)
            if (probeError != null) put("probeError", probeError)
        }

        companion object {
            fun fromJson(obj: JSONObject): ProbeResult = ProbeResult(
                videoMime = if (obj.isNull("videoMime")) null else obj.optString("videoMime", ""),
                keyFrameRate = if (obj.isNull("keyFrameRate")) null else obj.optDouble("keyFrameRate"),
                colorTransfer = if (obj.isNull("colorTransfer")) null else obj.optInt("colorTransfer"),
                colorStandard = if (obj.isNull("colorStandard")) null else obj.optInt("colorStandard"),
                captureFps = if (obj.isNull("captureFps")) null else obj.optDouble("captureFps"),
                frameCount = if (obj.isNull("frameCount")) null else obj.optLong("frameCount"),
                metaBitrate = if (obj.isNull("metaBitrate")) null else obj.optLong("metaBitrate"),
                probeError = if (obj.has("probeError") && !obj.isNull("probeError")) obj.optString("probeError") else null
            )
        }
    }

    @Synchronized
    fun indexAll(context: Context): Int {
        SlimmerState.setIndexInProgress(context, true)
        try {
            val slimmerDir = File(SLIMMER_DIR_PATH)
            if (!slimmerDir.exists()) slimmerDir.mkdirs()
            val incomingDir = File(slimmerDir, "incoming")
            if (!incomingDir.exists()) incomingDir.mkdirs()
            val nomedia = File(slimmerDir, ".nomedia")
            if (!nomedia.exists()) {
                try {
                    nomedia.createNewFile()
                } catch (_: Throwable) {
                }
            }

            val cacheFile = File(context.filesDir, CACHE_FILE_NAME)
            val cache = loadCache(cacheFile)
            val newCache = JSONObject()
            var cacheDirty = false

            val uri = MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
            val selection = "${MediaStore.Video.Media.RELATIVE_PATH} IN (?, ?) AND ${MediaStore.Video.Media.IS_PENDING} = 0"
            val selectionArgs = arrayOf("DCIM/Camera/", "Download/Quick Share/")
            val sortOrder = "${MediaStore.Video.Media.DATE_TAKEN} ASC, ${MediaStore.Video.Media.DISPLAY_NAME} ASC"

            val entries = JSONArray()
            context.contentResolver.query(uri, PROJECTION, selection, selectionArgs, sortOrder)?.use { cursor ->
                while (cursor.moveToNext()) {
                    val rowObj = cursorRowToJson(cursor, cache, newCache) { cacheDirty = true }
                    entries.put(rowObj)
                }
            }

            if (cacheDirty || newCache.length() != cache.length()) {
                saveCache(cacheFile, newCache)
            }

            val outTmp = File(slimmerDir, "index.json.tmp")
            val outFinal = File(INDEX_FILE_PATH)
            val jsonBytes = entries.toString().toByteArray(Charsets.UTF_8)
            FileOutputStream(outTmp).use { fos ->
                fos.write(jsonBytes)
                fos.flush()
                fos.fd.sync()
            }
            if (outFinal.exists()) {
                outFinal.delete()
            }
            if (!outTmp.renameTo(outFinal)) {
                outTmp.copyTo(outFinal, overwrite = true)
                outTmp.delete()
            }
            return entries.length()
        } finally {
            SlimmerState.setIndexInProgress(context, false)
        }
    }

    fun readSingleRow(context: Context, id: Long): JSONObject? {
        val uri = ContentUris.withAppendedId(
            MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
            id
        )
        val cacheFile = File(context.filesDir, CACHE_FILE_NAME)
        val cache = loadCache(cacheFile)
        val newCache = JSONObject()
        context.contentResolver.query(uri, PROJECTION, null, null, null)?.use { cursor ->
            if (cursor.moveToFirst()) {
                return cursorRowToJson(cursor, cache, newCache) {}
            }
        }
        return null
    }

    private fun cursorRowToJson(
        cursor: Cursor,
        cache: JSONObject,
        newCache: JSONObject,
        onCacheMiss: () -> Unit
    ): JSONObject {
        val id = cursor.getLong(0)
        val path = cursor.getString(1) ?: ""
        val name = cursor.getString(2) ?: ""
        val size = cursor.getLong(3)
        val rawDateTaken = cursor.getLong(4)
        val dateAdded = cursor.getLong(5)
        val dateModified = cursor.getLong(6)
        val dateTaken = when {
            rawDateTaken > 0L -> rawDateTaken
            dateModified > 0L -> dateModified * 1000L
            dateAdded > 0L -> dateAdded * 1000L
            else -> 0L
        }
        val durationMs = cursor.getLong(7)
        val width = cursor.getInt(8)
        val height = cursor.getInt(9)
        val orientation = cursor.getInt(10)
        val mime = cursor.getString(11) ?: ""
        val favorite = cursor.getInt(12) != 0

        val cacheKey = "$id|$size|$dateModified"
        val probe: ProbeResult = if (cache.has(cacheKey)) {
            val cachedObj = cache.optJSONObject(cacheKey)
            if (cachedObj != null && !cachedObj.has("probeError")) {
                newCache.put(cacheKey, cachedObj)
                ProbeResult.fromJson(cachedObj)
            } else {
                onCacheMiss()
                val fresh = probeFile(path)
                if (fresh.probeError == null) {
                    newCache.put(cacheKey, fresh.toJson())
                }
                fresh
            }
        } else {
            onCacheMiss()
            val fresh = probeFile(path)
            if (fresh.probeError == null) {
                newCache.put(cacheKey, fresh.toJson())
            }
            fresh
        }

        val durationSec = durationMs.toDouble() / 1000.0
        val computedFps: Double? = when {
            probe.keyFrameRate != null && probe.keyFrameRate > 0.0 -> probe.keyFrameRate
            probe.frameCount != null && probe.frameCount > 0L && durationSec > 0.0 ->
                probe.frameCount.toDouble() / durationSec
            else -> null
        }
        val bitrateMbps: Double = if (durationSec > 0.0 && size > 0L) {
            (size.toDouble() * 8.0) / durationSec / 1e6
        } else {
            0.0
        }

        return JSONObject().apply {
            put("id", id)
            put("path", path)
            put("name", name)
            put("size", size)
            put("dateTaken", dateTaken)
            put("dateAdded", dateAdded)
            put("dateModified", dateModified)
            put("durationMs", durationMs)
            put("width", width)
            put("height", height)
            put("orientation", orientation)
            put("mime", mime)
            put("videoMime", probe.videoMime ?: JSONObject.NULL)
            put("fps", computedFps ?: JSONObject.NULL)
            put("captureFps", probe.captureFps ?: JSONObject.NULL)
            put("colorTransfer", probe.colorTransfer ?: JSONObject.NULL)
            put("colorStandard", probe.colorStandard ?: JSONObject.NULL)
            put("bitrateMbps", bitrateMbps)
            put("favorite", favorite)
            if (probe.probeError != null) {
                put("probeError", probe.probeError)
            }
        }
    }

    private fun probeFile(path: String): ProbeResult {
        if (path.isBlank()) {
            return ProbeResult(probeError = "empty_path")
        }
        val f = File(path)
        if (!f.exists() || !f.isFile) {
            return ProbeResult(probeError = "file_not_found")
        }

        var videoMime: String? = null
        var keyFrameRate: Double? = null
        var colorTransfer: Int? = null
        var colorStandard: Int? = null
        var captureFps: Double? = null
        var frameCount: Long? = null
        var metaBitrate: Long? = null
        var errMsg: String? = null

        val extractor = MediaExtractor()
        try {
            extractor.setDataSource(path)
            val count = extractor.trackCount
            for (i in 0 until count) {
                val fmt = extractor.getTrackFormat(i)
                val m = fmt.getString(MediaFormat.KEY_MIME) ?: continue
                if (m.startsWith("video/")) {
                    videoMime = m
                    if (fmt.containsKey(MediaFormat.KEY_FRAME_RATE)) {
                        keyFrameRate = try {
                            fmt.getInteger(MediaFormat.KEY_FRAME_RATE).toDouble()
                        } catch (_: Throwable) {
                            try {
                                fmt.getFloat(MediaFormat.KEY_FRAME_RATE).toDouble()
                            } catch (_: Throwable) {
                                null
                            }
                        }
                    }
                    if (fmt.containsKey(MediaFormat.KEY_COLOR_TRANSFER)) {
                        try {
                            colorTransfer = fmt.getInteger(MediaFormat.KEY_COLOR_TRANSFER)
                        } catch (_: Throwable) {
                        }
                    }
                    if (fmt.containsKey(MediaFormat.KEY_COLOR_STANDARD)) {
                        try {
                            colorStandard = fmt.getInteger(MediaFormat.KEY_COLOR_STANDARD)
                        } catch (_: Throwable) {
                        }
                    }
                    break
                }
            }
        } catch (t: Throwable) {
            errMsg = "extractor: ${t.message ?: t.javaClass.simpleName}"
        } finally {
            try {
                extractor.release()
            } catch (_: Throwable) {
            }
        }

        val retriever = MediaMetadataRetriever()
        try {
            retriever.setDataSource(path)
            captureFps = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_CAPTURE_FRAMERATE)
                ?.toDoubleOrNull()
            frameCount = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_FRAME_COUNT)
                ?.toLongOrNull()
            metaBitrate = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_BITRATE)
                ?.toLongOrNull()
        } catch (t: Throwable) {
            if (errMsg == null) {
                errMsg = "retriever: ${t.message ?: t.javaClass.simpleName}"
            }
        } finally {
            try {
                retriever.release()
            } catch (_: Throwable) {
            }
        }

        if (videoMime == null && errMsg == null) {
            errMsg = "no_video_track"
        }

        return ProbeResult(
            videoMime = videoMime,
            keyFrameRate = keyFrameRate,
            colorTransfer = colorTransfer,
            colorStandard = colorStandard,
            captureFps = captureFps,
            frameCount = frameCount,
            metaBitrate = metaBitrate,
            probeError = errMsg
        )
    }

    private fun loadCache(file: File): JSONObject {
        if (!file.exists()) return JSONObject()
        return try {
            JSONObject(file.readText(Charsets.UTF_8))
        } catch (_: Throwable) {
            JSONObject()
        }
    }

    private fun saveCache(file: File, obj: JSONObject) {
        try {
            val tmp = File(file.parentFile, "${file.name}.tmp")
            tmp.writeText(obj.toString(), Charsets.UTF_8)
            if (file.exists()) file.delete()
            if (!tmp.renameTo(file)) {
                tmp.copyTo(file, overwrite = true)
                tmp.delete()
            }
        } catch (_: Throwable) {
        }
    }
}
