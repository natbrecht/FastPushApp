package com.quickpush.app.slimmer

import android.content.ContentProvider
import android.content.ContentValues
import android.content.Intent
import android.database.Cursor
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Binder
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.util.Base64
import androidx.core.content.ContextCompat
import com.quickpush.app.TransferService
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class SlimmerProvider : ContentProvider() {

    override fun onCreate(): Boolean {
        context?.let { SlimmerState.ensureInit(it) }
        return true
    }

    override fun query(
        uri: Uri,
        projection: Array<out String>?,
        selection: String?,
        selectionArgs: Array<out String>?,
        sortOrder: String?
    ): Cursor? = null

    override fun getType(uri: Uri): String? = null

    override fun insert(uri: Uri, values: ContentValues?): Uri? = null

    override fun delete(uri: Uri, selection: String?, selectionArgs: Array<out String>?): Int = 0

    override fun update(
        uri: Uri,
        values: ContentValues?,
        selection: String?,
        selectionArgs: Array<out String>?
    ): Int = 0

    override fun call(method: String, arg: String?, extras: Bundle?): Bundle {
        val uid = Binder.getCallingUid()
        if (uid != 0 && uid != 2000) throw SecurityException("slimmer: shell only")

        val ctx = context ?: return buildBundle(
            JSONObject().put("ok", false).put("error", "context_null")
        )

        val token = Binder.clearCallingIdentity()
        return try {
            SlimmerState.ensureInit(ctx)
            SlimmerState.onPing(ctx)
            val resultObj: JSONObject = when (method) {
                "wake" -> handleWake(ctx)
                "ping" -> handlePing(ctx)
                "index" -> handleIndex(ctx)
                "row" -> handleRow(ctx, extras)
                "swap" -> handleSwap(ctx, extras)
                "rescan" -> handleRescan(ctx, extras)
                "deleteTmp" -> handleDeleteTmp(extras)
                "report" -> handleReport(ctx, arg, extras)
                "setEnabled" -> handleSetEnabled(ctx, extras)
                "pilotClean" -> handlePilotClean(ctx)
                "deletePreview" -> handleDeletePreview(extras)
                else -> JSONObject().put("ok", false).put("error", "unknown_method: $method")
            }
            buildBundle(resultObj)
        } catch (t: Throwable) {
            val errObj = JSONObject()
                .put("ok", false)
                .put("error", "${t.javaClass.simpleName}: ${t.message ?: ""}")
            buildBundle(errObj)
        } finally {
            Binder.restoreCallingIdentity(token)
        }
    }

    private fun handleWake(ctx: android.content.Context): JSONObject {
        val wakeIntent = Intent(ctx.applicationContext, TransferService::class.java)
            .setAction(TransferService.ACTION_WAKE)
        ContextCompat.startForegroundService(ctx.applicationContext, wakeIntent)
        return JSONObject().put("ok", true)
    }

    private fun handlePing(ctx: android.content.Context): JSONObject {
        val rootDir = File("/storage/emulated/0/.quickpush_slimmer")
        val incomingDir = File(rootDir, "incoming")
        val previewsDir = File(rootDir, "previews")
        val nomedia = File(rootDir, ".nomedia")
        if (!rootDir.exists()) rootDir.mkdirs()
        if (!incomingDir.exists()) incomingDir.mkdirs()
        if (!previewsDir.exists()) previewsDir.mkdirs()
        if (!nomedia.exists()) {
            try {
                nomedia.createNewFile()
            } catch (_: Throwable) {
            }
        }
        val storageManager = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            Environment.isExternalStorageManager()
        } else {
            true
        }
        val freeBytes = try {
            Environment.getExternalStorageDirectory().usableSpace
        } catch (_: Throwable) {
            0L
        }
        SlimmerState.onPing(ctx)
        val enabled = SlimmerState.isEnabled(ctx)
        return JSONObject()
            .put("ok", true)
            .put("version", 1)
            .put("storageManager", storageManager)
            .put("freeBytes", freeBytes)
            .put("enabled", enabled)
    }

    private fun handleIndex(ctx: android.content.Context): JSONObject {
        val enabled = SlimmerState.isEnabled(ctx)
        val count = VideoIndexer.indexAll(ctx)
        return JSONObject()
            .put("ok", true)
            .put("path", VideoIndexer.INDEX_FILE_PATH)
            .put("count", count)
            .put("enabled", enabled)
    }

    private fun handleRow(ctx: android.content.Context, extras: Bundle?): JSONObject {
        val id = extractLong(extras, "id")
            ?: return JSONObject().put("ok", false).put("error", "missing_id")
        val row = VideoIndexer.readSingleRow(ctx, id)
            ?: return JSONObject().put("ok", false).put("error", "row_not_found: $id")
        return JSONObject()
            .put("ok", true)
            .put("row", row)
    }

    private fun handleSwap(ctx: android.content.Context, extras: Bundle?): JSONObject {
        val id = extractLong(extras, "id")
            ?: return JSONObject().put("ok", false).put("error", "missing_id")
        val tmp = extras?.getString("tmp")
            ?: return JSONObject().put("ok", false).put("error", "missing_tmp")
        val expectedSize = extractLong(extras, "expectedSize")
            ?: return JSONObject().put("ok", false).put("error", "missing_expectedSize")
        return SwapOps.swap(ctx, id, tmp, expectedSize)
    }

    private fun handleRescan(ctx: android.content.Context, extras: Bundle?): JSONObject {
        val path = extras?.getString("path")
            ?: return JSONObject().put("ok", false).put("error", "missing_path")
        val latch = CountDownLatch(1)
        var scannedUri: String? = null
        MediaScannerConnection.scanFile(ctx, arrayOf(path), null) { _, uri ->
            scannedUri = uri?.toString()
            latch.countDown()
        }
        val completed = latch.await(30, TimeUnit.SECONDS)
        return if (completed) {
            JSONObject()
                .put("ok", true)
                .put("uri", scannedUri ?: "")
        } else {
            JSONObject()
                .put("ok", false)
                .put("error", "rescan_timeout")
        }
    }

    private fun handleDeleteTmp(extras: Bundle?): JSONObject {
        val tmpPath = extras?.getString("tmp")
            ?: return JSONObject().put("ok", false).put("error", "missing_tmp")
        val f = File(tmpPath)
        val canon = f.canonicalPath.replace('\\', '/')
        val allowedPrefix = "/storage/emulated/0/.quickpush_slimmer/"
        if (!canon.startsWith(allowedPrefix) || canon == "/storage/emulated/0/.quickpush_slimmer") {
            return JSONObject()
                .put("ok", false)
                .put("error", "forbidden_delete_path: $canon")
        }
        if (f.exists()) {
            if (!f.delete()) {
                return JSONObject().put("ok", false).put("error", "delete_failed: $canon")
            }
        }
        return JSONObject().put("ok", true)
    }

    private fun handleReport(ctx: android.content.Context, arg: String?, extras: Bundle?): JSONObject {
        val gzb64 = extras?.getString("gzb64")
        val b64 = extras?.getString("b64")
        val jsonStr = when {
            !gzb64.isNullOrBlank() -> {
                val compressed = Base64.decode(gzb64, Base64.URL_SAFE or Base64.NO_WRAP)
                java.util.zip.GZIPInputStream(java.io.ByteArrayInputStream(compressed))
                    .bufferedReader(Charsets.UTF_8)
                    .use { it.readText() }
            }
            !b64.isNullOrBlank() -> String(Base64.decode(b64, Base64.URL_SAFE or Base64.NO_WRAP), Charsets.UTF_8)
            !arg.isNullOrBlank() -> arg
            else -> extras?.getString("json")
        } ?: return JSONObject().put("ok", false).put("error", "missing_json")
        SlimmerState.onReport(ctx, jsonStr)
        val revArr = JSONArray()
        for (rid in SlimmerState.getPendingReverts(ctx)) {
            revArr.put(rid)
        }
        return JSONObject()
            .put("ok", true)
            .put("enabled", SlimmerState.isEnabled(ctx))
            .put("revertIds", revArr)
            .put("triageActions", SlimmerState.getPendingTriageActions(ctx))
    }

    @Suppress("DEPRECATION")
    private fun handleSetEnabled(ctx: android.content.Context, extras: Bundle?): JSONObject {
        val enabled = when {
            extras == null -> true
            extras.containsKey("enabled") -> {
                val raw = extras.get("enabled")
                when (raw) {
                    is Boolean -> raw
                    is String -> raw.equals("true", ignoreCase = true) || raw == "1"
                    is Number -> raw.toInt() != 0
                    else -> true
                }
            }
            else -> true
        }
        SlimmerState.setEnabled(ctx, enabled)
        return JSONObject()
            .put("ok", true)
            .put("enabled", SlimmerState.isEnabled(ctx))
    }

    private fun handlePilotClean(ctx: android.content.Context): JSONObject {
        val pilotDir = File("/storage/emulated/0/DCIM/SlimmerPilot")
        if (!pilotDir.exists()) {
            return JSONObject().put("ok", true).put("deleted", 0)
        }
        val canonDir = pilotDir.canonicalPath.replace('\\', '/')
        if (canonDir != "/storage/emulated/0/DCIM/SlimmerPilot") {
            return JSONObject().put("ok", false).put("error", "unexpected_pilot_dir: $canonDir")
        }
        val files = pilotDir.listFiles() ?: emptyArray()
        val deletedPaths = ArrayList<String>()
        for (f in files) {
            val cf = f.canonicalPath.replace('\\', '/')
            if (cf.startsWith("/storage/emulated/0/DCIM/SlimmerPilot/") && f.isFile) {
                if (f.delete()) {
                    deletedPaths += cf
                }
            }
        }
        if (deletedPaths.isNotEmpty()) {
            val latch = CountDownLatch(deletedPaths.size)
            MediaScannerConnection.scanFile(ctx, deletedPaths.toTypedArray(), null) { _, _ ->
                latch.countDown()
            }
            latch.await(30, TimeUnit.SECONDS)
        }
        return JSONObject()
            .put("ok", true)
            .put("deleted", deletedPaths.size)
    }

    private fun handleDeletePreview(extras: Bundle?): JSONObject {
        val jobId = extractLong(extras, "jobId")
            ?: return JSONObject().put("ok", false).put("error", "missing_jobId")
        if (jobId <= 0L) {
            return JSONObject().put("ok", false).put("error", "invalid_jobId: $jobId")
        }
        val target = File("/storage/emulated/0/.quickpush_slimmer/previews/$jobId")
        val canon = target.canonicalPath.replace('\\', '/')
        val expectedPrefix = "/storage/emulated/0/.quickpush_slimmer/previews/"
        if (!canon.startsWith(expectedPrefix)) {
            return JSONObject().put("ok", false).put("error", "forbidden_preview_path: $canon")
        }
        if (target.exists()) {
            target.deleteRecursively()
        }
        return JSONObject().put("ok", true)
    }

    @Suppress("DEPRECATION")
    private fun extractLong(extras: Bundle?, key: String): Long? {
        if (extras == null || !extras.containsKey(key)) return null
        return when (val v = extras.get(key)) {
            is Long -> v
            is Int -> v.toLong()
            is Number -> v.toLong()
            is String -> v.toLongOrNull()
            else -> null
        }
    }

    private fun buildBundle(obj: JSONObject): Bundle {
        val singleLineJson = obj.toString()
        return Bundle().apply {
            putBoolean("ok", obj.optBoolean("ok", false))
            if (obj.has("error")) {
                putString("error", obj.optString("error"))
            }
            if (obj.has("version")) {
                putInt("version", obj.optInt("version"))
            }
            if (obj.has("storageManager")) {
                putBoolean("storageManager", obj.optBoolean("storageManager"))
            }
            if (obj.has("freeBytes")) {
                putLong("freeBytes", obj.optLong("freeBytes"))
            }
            if (obj.has("enabled")) {
                putBoolean("enabled", obj.optBoolean("enabled"))
            }
            if (obj.has("path")) {
                putString("path", obj.optString("path"))
            }
            if (obj.has("count")) {
                putInt("count", obj.optInt("count"))
            }
            if (obj.has("bytesWritten")) {
                putLong("bytesWritten", obj.optLong("bytesWritten"))
            }
            if (obj.has("uri")) {
                putString("uri", obj.optString("uri"))
            }
            putString("json", singleLineJson)
        }
    }
}
