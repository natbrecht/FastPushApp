package com.quickpush.app.slimmer

import android.content.ContentUris
import android.content.Context
import android.os.Environment
import android.provider.MediaStore
import android.util.Log
import org.json.JSONObject
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream

object SwapOps {
    private const val TAG = "SlimmerSwapOps"
    private const val INCOMING_PREFIX = "/storage/emulated/0/.quickpush_slimmer/incoming/"
    private const val BUF_SIZE = 4 * 1024 * 1024 // 4 MiB

    fun swap(context: Context, id: Long, tmpPath: String, expectedSize: Long): JSONObject {
        if (id <= 0L) {
            return JSONObject().put("ok", false).put("error", "invalid_id: $id")
        }
        if (expectedSize <= 0L) {
            return JSONObject().put("ok", false).put("error", "invalid_expected_size: $expectedSize")
        }
        if (tmpPath.isBlank()) {
            return JSONObject().put("ok", false).put("error", "empty_tmp_path")
        }

        val tmp = File(tmpPath)
        val canonicalTmp = try {
            tmp.canonicalPath.replace('\\', '/')
        } catch (t: Throwable) {
            return JSONObject().put("ok", false).put("error", "canonical_path_failed: ${t.message}")
        }

        if (!canonicalTmp.startsWith(INCOMING_PREFIX)) {
            return JSONObject().put("ok", false)
                .put("error", "tmp_outside_incoming: $canonicalTmp")
        }
        if (!tmp.exists() || !tmp.isFile) {
            return JSONObject().put("ok", false)
                .put("error", "tmp_not_found: $canonicalTmp")
        }
        val actualTmpSize = tmp.length()
        if (actualTmpSize != expectedSize) {
            return JSONObject().put("ok", false)
                .put("error", "tmp_size_mismatch: actual=$actualTmpSize expected=$expectedSize")
        }

        val freeBytes = try {
            Environment.getExternalStorageDirectory().usableSpace
        } catch (_: Throwable) {
            -1L
        }
        Log.i(TAG, "swap start id=$id tmp=$canonicalTmp expectedSize=$expectedSize freeBytes=$freeBytes")

        val uri = ContentUris.withAppendedId(
            MediaStore.Video.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY),
            id
        )

        SlimmerState.setSwapInProgress(context, true)
        try {
            var bytesWritten = 0L
            val pfd = context.contentResolver.openFileDescriptor(uri, "rwt")
                ?: return JSONObject().put("ok", false).put("error", "openFileDescriptor_returned_null")

            pfd.use { fd ->
                FileOutputStream(fd.fileDescriptor).use { out ->
                    FileInputStream(tmp).use { input ->
                        val buf = ByteArray(BUF_SIZE)
                        while (true) {
                            val r = input.read(buf)
                            if (r <= 0) break
                            out.write(buf, 0, r)
                            bytesWritten += r
                        }
                    }
                    out.flush()
                    fd.fileDescriptor.sync()
                }
            }

            if (bytesWritten != expectedSize) {
                return JSONObject().put("ok", false)
                    .put("error", "bytes_written_mismatch: written=$bytesWritten expected=$expectedSize")
                    .put("bytesWritten", bytesWritten)
            }

            Log.i(TAG, "swap complete id=$id bytesWritten=$bytesWritten")
            return JSONObject()
                .put("ok", true)
                .put("bytesWritten", bytesWritten)
                .put("freeBytes", freeBytes)
        } finally {
            SlimmerState.setSwapInProgress(context, false)
        }
    }
}
