package com.quickpush.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ContentResolver
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.OpenableColumns
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.nio.ByteBuffer
import java.security.MessageDigest
import java.util.Locale
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

enum class LinkStatus {
    CHECKING, USB, WIFI, OFFLINE
}

data class TransferUi(
    val percent: Int = 0,
    val finished: Boolean = false,
    val failed: Boolean = false,
    val cancelled: Boolean = false,
    val active: Boolean = false,
    val route: String = "",
    val speedBytesPerSec: Long = 0L,
    val etaSeconds: Long = -1L,
    val currentFileIndex: Int = 0,
    val totalFiles: Int = 0,
    val currentFileName: String = "",
    val sentBytes: Long = 0L,
    val totalBytes: Long = 0L,
    val elapsedMillis: Long = 0L,
    val isTextPush: Boolean = false,
    val isReceiving: Boolean = false
)

fun formatTelemetryBytes(bytes: Long): String {
    if (bytes < 1024L) return "$bytes B"
    val kb = bytes / 1024.0
    if (kb < 1024.0) return String.format(Locale.US, "%.1f KB", kb)
    val mb = kb / 1024.0
    if (mb < 1024.0) return String.format(Locale.US, "%.1f MB", mb)
    val gb = mb / 1024.0
    return String.format(Locale.US, "%.2f GB", gb)
}

fun formatTelemetrySpeed(bytesPerSec: Long): String {
    if (bytesPerSec <= 0L) return "— MB/s"
    val mb = bytesPerSec / (1024.0 * 1024.0)
    return if (mb >= 10.0) {
        String.format(Locale.US, "%.0f MB/s", mb)
    } else if (mb >= 1.0) {
        String.format(Locale.US, "%.1f MB/s", mb)
    } else {
        val kb = bytesPerSec / 1024.0
        String.format(Locale.US, "%.0f KB/s", kb)
    }
}

fun formatTelemetryEta(etaSeconds: Long): String {
    if (etaSeconds < 0L) return "—"
    if (etaSeconds == 0L) return "<1s left"
    if (etaSeconds < 60L) return "${etaSeconds}s left"
    val m = etaSeconds / 60L
    val s = etaSeconds % 60L
    return "${m}m ${s}s left"
}

fun formatTelemetryElapsed(elapsedMillis: Long): String {
    val totalSec = (elapsedMillis / 1000L).coerceAtLeast(0L)
    val m = totalSec / 60L
    val s = totalSec % 60L
    return String.format(Locale.US, "%d:%02d", m, s)
}

/** Shared progress, observed by the activity UI. */
object TransferState {
    val ui = MutableStateFlow(TransferUi())
}

/** The receiver answered 'E': it got the bytes but couldn't store all of them. */
private class ReceiverSaveFailed : Exception("Receiver could not save every file")

private class Item(
    val name: String,
    var size: Long,
    val file: File? = null,
    val uri: Uri? = null,
    var temp: File? = null
)

private class IncomingConnection(
    val socket: Socket,
    val firstSize: Long,
    val firstRawName: String
)

private class RateTracker(startNano: Long) {
    private val history = ArrayDeque<Pair<Long, Long>>()
    private var lastSampleNano = startNano
    private var lastSampleBytes = 0L

    var displayedSpeed: Long = 0L
        private set
    var displayedEta: Long = -1L
        private set

    init {
        history.addLast(startNano to 0L)
    }

    /**
     * Updates speed and ETA at most twice a second (every 500 ms):
     * - displayedSpeed = real-time speed over the latest 500 ms window
     * - displayedEta = remaining time from the last 5 seconds average speed
     */
    fun onProgress(nowNano: Long, sentBytes: Long, totalBytes: Long): Boolean {
        val dt = nowNano - lastSampleNano
        if (dt < 500_000_000L) return false

        displayedSpeed = ((sentBytes - lastSampleBytes).coerceAtLeast(0L) * 1_000_000_000L) / dt
        lastSampleNano = nowNano
        lastSampleBytes = sentBytes

        history.addLast(nowNano to sentBytes)
        while (history.size > 2 && nowNano - history.first().first > 5_000_000_000L) {
            history.removeFirst()
        }

        val anchor = history.first()
        val windowNs = (nowNano - anchor.first).coerceAtLeast(1L)
        val avg5sSpeed = ((sentBytes - anchor.second).coerceAtLeast(0L) * 1_000_000_000L) / windowNs
        displayedEta = if (avg5sSpeed > 0L && totalBytes > 0L) {
            (totalBytes - sentBytes).coerceAtLeast(0L) / avg5sSpeed
        } else {
            -1L
        }
        return true
    }
}

/**
 * Foreground service that owns the transfer, so it survives the UI being closed
 * or the app being backgrounded.
 */
class TransferService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val mutex = Mutex()
    private val pending = AtomicInteger(0)
    private val cancelGen = AtomicInteger(0)
    @Volatile private var activeSocket: Socket? = null
    @Volatile private var transferThread: Thread? = null
    @Volatile private var readerThread: Thread? = null
    @Volatile private var currentJob: Job? = null
    private lateinit var nm: NotificationManager

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        activeInstance = this
        ensureReceiverStarted(applicationContext)
        nm = getSystemService(NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= 26) {
            nm.createNotificationChannel(
                NotificationChannel(CH_PROGRESS, "Transfer progress", NotificationManager.IMPORTANCE_LOW)
            )
            nm.createNotificationChannel(
                NotificationChannel(CH_DONE, "Transfer result", NotificationManager.IMPORTANCE_DEFAULT)
            )
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_CANCEL) {
            cancelTransfer()
            return START_NOT_STICKY
        }
        val isWake = intent?.action == ACTION_WAKE
        val isIncomingAction = intent?.action == ACTION_INCOMING || isWake
        ServiceCompat.startForeground(
            this, ID_PROGRESS, progressNotification(0, "Starting…", receiving = isIncomingAction),
            if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC else 0
        )
        if (isIncomingAction) {
            val gen = cancelGen.get()
            pending.incrementAndGet()
            currentJob = scope.launch {
                try {
                    mutex.withLock {
                        if (isWake) {
                            // The PC wakes us over adb right before connecting through `adb forward`;
                            // stay in the foreground briefly so that connection can be handed over.
                            val deadline = System.currentTimeMillis() + 3500L
                            while (incomingConnections.isEmpty() && System.currentTimeMillis() < deadline && !isCancelled(gen)) {
                                Thread.sleep(40)
                            }
                        }
                        while (true) {
                            val inc = incomingConnections.poll() ?: break
                            if (isCancelled(gen)) {
                                try { inc.socket.close() } catch (_: Exception) {}
                            } else {
                                runIncomingBatch(inc, gen)
                            }
                        }
                    }
                } finally {
                    if (pending.decrementAndGet() == 0 && !isCancelled(gen)) {
                        stopSelfClean()
                    }
                }
            }
            return START_NOT_STICKY
        }
        val clip = intent?.clipData
        val uris = if (clip == null) emptyList() else (0 until clip.itemCount).mapNotNull { clip.getItemAt(it).uri }
        val paths = intent?.getStringArrayListExtra(EXTRA_PATHS) ?: emptyList()
        val wrapFolder = intent?.getStringExtra(EXTRA_WRAP_FOLDER)?.takeIf { it.isNotBlank() }
        val sharedText = intent?.getStringExtra(EXTRA_SHARED_TEXT)?.takeIf { it.isNotBlank() }

        if (uris.isEmpty() && paths.isEmpty() && sharedText == null) {
            if (pending.get() == 0) stopSelfClean()
            return START_NOT_STICKY
        }
        val gen = cancelGen.get()
        pending.incrementAndGet()
        currentJob = scope.launch {
            try {
                mutex.withLock {
                    if (!isCancelled(gen)) {
                        if (sharedText != null) {
                            runTextBatch(sharedText, gen)
                        } else {
                            runBatch(uris, paths, wrapFolder, gen)
                        }
                    }
                }
            } finally {
                if (pending.decrementAndGet() == 0 && !isCancelled(gen)) {
                    stopSelfClean()
                }
            }
        }
        return START_NOT_STICKY
    }

    private fun isCancelled(gen: Int): Boolean = cancelGen.get() != gen

    private fun cancelTransfer() {
        cancelGen.incrementAndGet()
        try { activeSocket?.close() } catch (_: Exception) {}
        transferThread?.interrupt()
        readerThread?.interrupt()
        currentJob?.cancel()
        pending.set(0)
        TransferState.ui.value = TransferUi(cancelled = true, active = false)
        try { nm.cancel(ID_PROGRESS) } catch (_: Exception) {}
        stopSelfClean()
    }

    private fun stopSelfClean() {
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        if (activeInstance === this) activeInstance = null
        try { activeSocket?.close() } catch (_: Exception) {}
        transferThread?.interrupt()
        readerThread?.interrupt()
        scope.cancel()
        super.onDestroy()
    }

    // ---------- notifications ----------
    private fun cancelPendingIntent(): PendingIntent =
        PendingIntent.getService(
            this,
            0,
            Intent(this, TransferService::class.java).setAction(ACTION_CANCEL),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

    private fun progressNotification(pct: Int, text: String, receiving: Boolean = false, route: String = ""): Notification =
        NotificationCompat.Builder(this, CH_PROGRESS)
            .setSmallIcon(if (receiving) android.R.drawable.stat_sys_download else android.R.drawable.stat_sys_upload)
            .setContentTitle(
                when {
                    !receiving -> "Sending"
                    route.isNotBlank() -> "Receiving via $route"
                    else -> "Receiving"
                }
            )
            .setContentText(text)
            .setColor(0xFFD4AF37.toInt())
            .setProgress(100, pct, false)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .addAction(
                android.R.drawable.ic_menu_close_clear_cancel,
                "Cancel",
                cancelPendingIntent()
            )
            .build()

    private fun notifyProgress(uiState: TransferUi, gen: Int) {
        if (isCancelled(gen)) return
        val prefs = Prefs(this)
        val parts = ArrayList<String>()
        parts += "${uiState.percent}%"
        if (prefs.showRoute && uiState.route.isNotBlank()) parts += uiState.route
        if (prefs.showSpeed && uiState.speedBytesPerSec > 0L) parts += formatTelemetrySpeed(uiState.speedBytesPerSec)
        if (prefs.showEta && uiState.etaSeconds >= 0L) parts += formatTelemetryEta(uiState.etaSeconds)
        if (prefs.showFile && uiState.totalFiles > 0) parts += "${uiState.currentFileIndex}/${uiState.totalFiles}"
        val summary = parts.joinToString(" · ")
        try {
            nm.notify(ID_PROGRESS, progressNotification(uiState.percent, summary, receiving = uiState.isReceiving, route = uiState.route))
        } catch (_: SecurityException) {}
    }

    private fun notifyResult(title: String, text: String, ok: Boolean, openReceived: Boolean = false) {
        val builder = NotificationCompat.Builder(this, CH_DONE)
            .setSmallIcon(if (ok) android.R.drawable.stat_sys_upload_done else android.R.drawable.stat_notify_error)
            .setContentTitle(title)
            .setContentText(text)
            .setColor(0xFFD4AF37.toInt())
            .setAutoCancel(true)
            .setTimeoutAfter(10_000)
        if (openReceived) {
            val launchIntent = Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
                putExtra("open_received", true)
            }
            val pi = PendingIntent.getActivity(
                this,
                ID_DONE,
                launchIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            builder.setContentIntent(pi)
        }
        try { nm.notify(ID_DONE, builder.build()) } catch (_: SecurityException) {}
    }

    private fun sanitizeSegment(seg: String): String =
        seg.replace(Regex("[<>:\"|?*\\x00-\\x1f]"), "_").trim(' ', '.').ifEmpty { "_" }

    private fun resolveRelativeParts(rawName: String): List<String> =
        rawName.replace('\\', '/')
            .split('/')
            .map { sanitizeSegment(it) }
            .filter { it.isNotEmpty() && it != "." && it != ".." }
            .ifEmpty { listOf("file") }

    private fun reserveUniqueDir(parent: File, name: String): String {
        var n = 0
        while (true) {
            val candidateName = if (n == 0) name else "$name ($n)"
            val candidate = File(parent, candidateName)
            if (!candidate.exists() && candidate.mkdirs()) return candidateName
            n++
        }
    }

    private fun createUniqueFile(dir: File, name: String): File {
        dir.mkdirs()
        val dot = name.lastIndexOf('.')
        val stem = if (dot > 0) name.substring(0, dot) else name
        val ext = if (dot > 0) name.substring(dot) else ""
        var n = 0
        while (true) {
            val candidate = File(dir, if (n == 0) name else "$stem ($n)$ext")
            if (candidate.createNewFile()) return candidate
            n++
        }
    }

    private fun handleIncomingSharedText(text: String, autoOpen: Boolean) {
        Handler(Looper.getMainLooper()).post {
            try {
                val cm = getSystemService(CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText("QuickPush", text))
            } catch (_: Exception) {}
            if (autoOpen) {
                val match = Regex("https?://\\S+").find(text.trim())
                if (match != null) {
                    try {
                        val viewIntent = Intent(Intent.ACTION_VIEW, Uri.parse(match.value)).apply {
                            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                        }
                        startActivity(viewIntent)
                    } catch (_: Exception) {}
                }
            }
        }
    }

    private fun runIncomingBatch(inc: IncomingConnection, gen: Int) {
        val socket = inc.socket
        if (isCancelled(gen)) {
            try { socket.close() } catch (_: Exception) {}
            return
        }
        activeSocket = socket
        transferThread = Thread.currentThread()
        val inRoute = if (socket.inetAddress?.isLoopbackAddress == true) "USB" else "Tailscale"
        val prefs = Prefs(this)
        var receivedFiles = 0
        var receivedText = false
        var autoInstallRequested = false
        var autoInstallApproved = false
        val receivedApks = ArrayList<File>()
        val scannedPaths = ArrayList<String>()

        try {
            socket.use { s ->
                s.soTimeout = 0
                val inp = s.getInputStream()
                val out = s.getOutputStream()

                val destRoot = File(Environment.getExternalStorageDirectory(), prefs.receiveFolder)
                destRoot.mkdirs()
                val rootDirMap = HashMap<String, String>()

                var totalBytes = 1L
                var totalFiles = 0
                var hasBatchHeader = false
                var receivedBytes = 0L
                var fileIndex = 0
                var lastPct = -1
                val startNano = System.nanoTime()
                val rateTracker = RateTracker(startNano)
                val ioBuf = ByteArray(MAX_CHUNK)
                var fileUiStarted = false

                fun ensureFileReceiveUi(initFiles: Int, initBytes: Long) {
                    if (fileUiStarted) return
                    fileUiStarted = true
                    TransferState.ui.value = TransferUi(
                        percent = 0,
                        active = true,
                        route = inRoute,
                        totalFiles = initFiles,
                        totalBytes = initBytes,
                        isReceiving = true
                    )
                    if (prefs.popUpOnReceive) {
                        try {
                            val pop = Intent(this@TransferService, MainActivity::class.java).apply {
                                addFlags(
                                    Intent.FLAG_ACTIVITY_NEW_TASK or
                                        Intent.FLAG_ACTIVITY_SINGLE_TOP or
                                        Intent.FLAG_ACTIVITY_REORDER_TO_FRONT
                                )
                                putExtra("incoming_transfer", true)
                            }
                            startActivity(pop)
                        } catch (_: Exception) {}
                    }
                }

                var useFirstFrame = true
                while (!isCancelled(gen)) {
                    val size: Long
                    val rawName: String
                    if (useFirstFrame) {
                        useFirstFrame = false
                        size = inc.firstSize
                        rawName = inc.firstRawName
                    } else {
                        val head = readExactStatic(inp, 8) ?: break
                        size = ByteBuffer.wrap(head).long
                        val nlenBytes = readExactStatic(inp, 2) ?: break
                        val nlen = ByteBuffer.wrap(nlenBytes).short.toInt() and 0xFFFF
                        val nameBytes = readExactStatic(inp, nlen) ?: break
                        rawName = String(nameBytes, Charsets.UTF_8)
                    }

                    if (rawName == "__QUICKPUSH_PHONE_CFG__") {
                        if (size in 1..4096) {
                            readExactStatic(inp, size.toInt())
                        }
                        continue
                    }

                    if (rawName.startsWith("__QUICKPUSH_BATCH__:")) {
                        hasBatchHeader = true
                        totalBytes = size.coerceAtLeast(1L)
                        totalFiles = rawName.substringAfter(':').toIntOrNull() ?: 1
                        ensureFileReceiveUi(totalFiles, totalBytes)
                        continue
                    }

                    if (rawName == "__QUICKPUSH_AUTO_INSTALL__") {
                        if (size < 0L || size > 512L) break
                        val payload = if (size > 0L) readExactStatic(inp, size.toInt()) ?: break else ByteArray(0)
                        val incomingCode = String(payload, Charsets.UTF_8).trim()
                        val expectedCode = prefs.autoInstallCode.trim()
                        autoInstallRequested = true
                        if (expectedCode.isNotEmpty() && incomingCode.isNotEmpty() && !isInstallCodeLockedOut()) {
                            val a = incomingCode.toByteArray(Charsets.UTF_8)
                            val b = expectedCode.toByteArray(Charsets.UTF_8)
                            if (MessageDigest.isEqual(a, b)) {
                                resetInstallCodeFailures()
                                autoInstallApproved = true
                            } else {
                                recordInstallCodeFailure()
                            }
                        }
                        continue
                    }

                    if (rawName == "__QUICKPUSH_TEXT_OPEN__" || rawName == "__QUICKPUSH_TEXT_CLIP__") {
                        if (size < 0L || size > 10L * 1024L * 1024L) break
                        val payload = if (size > 0L) readExactStatic(inp, size.toInt()) ?: break else ByteArray(0)
                        val text = String(payload, Charsets.UTF_8)
                        handleIncomingSharedText(text, autoOpen = (rawName == "__QUICKPUSH_TEXT_OPEN__"))
                        receivedText = true
                        continue
                    }

                    fileIndex++
                    if (!hasBatchHeader) {
                        totalBytes = (receivedBytes + size).coerceAtLeast(1L)
                        totalFiles = fileIndex
                    }
                    ensureFileReceiveUi(totalFiles, totalBytes)

                    val parts = resolveRelativeParts(rawName)
                    val targetDir: File
                    val filename: String
                    if (parts.size == 1) {
                        targetDir = destRoot
                        filename = parts[0]
                    } else {
                        val top = parts[0]
                        val mappedTop = rootDirMap.getOrPut(top) { reserveUniqueDir(destRoot, top) }
                        var sub = File(destRoot, mappedTop)
                        for (i in 1 until parts.size - 1) {
                            sub = File(sub, parts[i])
                        }
                        sub.mkdirs()
                        targetDir = sub
                        filename = parts.last()
                    }

                    val destFile = createUniqueFile(targetDir, filename)
                    var remaining = size
                    var complete = false
                    try {
                        FileOutputStream(destFile).use { fos ->
                            while (remaining > 0) {
                                if (isCancelled(gen) || Thread.currentThread().isInterrupted) {
                                    throw CancellationException("Cancelled")
                                }
                                val toRead = minOf(ioBuf.size.toLong(), remaining).toInt()
                                val n = inp.read(ioBuf, 0, toRead)
                                if (n <= 0) break
                                fos.write(ioBuf, 0, n)
                                remaining -= n
                                receivedBytes += n

                                val now = System.nanoTime()
                                val rateTick = rateTracker.onProgress(now, receivedBytes, totalBytes)
                                val pct = if (totalBytes > 0L) {
                                    (receivedBytes * 100L / totalBytes).toInt().coerceIn(0, 100)
                                } else 0
                                if ((pct != lastPct || rateTick) && !isCancelled(gen)) {
                                    lastPct = pct
                                    val elapsedMs = ((now - startNano) / 1_000_000L).coerceAtLeast(1L)
                                    val nextUi = TransferUi(
                                        percent = pct,
                                        active = true,
                                        route = inRoute,
                                        speedBytesPerSec = rateTracker.displayedSpeed,
                                        etaSeconds = rateTracker.displayedEta,
                                        currentFileIndex = fileIndex,
                                        totalFiles = totalFiles.coerceAtLeast(fileIndex),
                                        currentFileName = filename,
                                        sentBytes = receivedBytes,
                                        totalBytes = totalBytes.coerceAtLeast(receivedBytes),
                                        elapsedMillis = elapsedMs,
                                        isReceiving = true
                                    )
                                    TransferState.ui.value = nextUi
                                    if (rateTick) notifyProgress(nextUi, gen)
                                }
                            }
                        }
                        complete = (remaining == 0L) && !isCancelled(gen)
                    } finally {
                        if (!complete) {
                            // Tell the sender this batch didn't fully land ('D' would mean it did).
                            try {
                                out.write('E'.code)
                                out.flush()
                            } catch (_: Exception) {}
                            destFile.delete()
                            var p = destFile.parentFile
                            while (p != null && p != destRoot && p.absolutePath.startsWith(destRoot.absolutePath)) {
                                val children = p.list()
                                if (children != null && children.isEmpty()) {
                                    p.delete()
                                    p = p.parentFile
                                } else {
                                    break
                                }
                            }
                        }
                    }
                    if (!complete) throw IllegalStateException("Incomplete incoming file")
                    receivedFiles++
                    scannedPaths += destFile.absolutePath
                    if (destFile.extension.equals("apk", ignoreCase = true)) {
                        receivedApks += destFile
                    }
                }

                try {
                    out.write('D'.code)
                    out.flush()
                } catch (_: Exception) {}
            }

            if (isCancelled(gen)) return
            if (scannedPaths.isNotEmpty()) {
                MediaScannerConnection.scanFile(applicationContext, scannedPaths.toTypedArray(), null, null)
                invalidateBrowserCaches()
            }
            if (receivedFiles > 0) {
                val prev = TransferState.ui.value
                TransferState.ui.value = prev.copy(
                    percent = 100,
                    finished = true,
                    active = true,
                    etaSeconds = 0L,
                    isReceiving = true
                )
                if (autoInstallApproved && receivedApks.isNotEmpty()) {
                    for (apk in receivedApks) {
                        ApkInstaller.install(applicationContext, apk)
                    }
                    notifyResult(
                        "Installing via $inRoute",
                        "Installing " + receivedApks.joinToString(", ") { it.name },
                        true,
                        openReceived = true
                    )
                } else if (autoInstallRequested && receivedApks.isNotEmpty()) {
                    val reason = if (prefs.autoInstallCode.isBlank()) {
                        "Set an Auto-Install code in Settings to enable auto-install."
                    } else {
                        "Auto-install code did not match; saved to ${prefs.receiveFolder}."
                    }
                    notifyResult("APK saved (not installed)", reason, true, openReceived = true)
                } else {
                    notifyResult(
                        "Received via $inRoute",
                        "Saved $receivedFiles file" + (if (receivedFiles == 1) "" else "s") +
                            " to ${prefs.receiveFolder}",
                        true,
                        openReceived = true
                    )
                }
            } else if (receivedText) {
                notifyResult("Received via $inRoute", "Copied shared text/link to clipboard", true)
            } else {
                TransferState.ui.value = TransferUi(active = false)
            }
        } catch (e: Throwable) {
            if (isCancelled(gen) || e is CancellationException || e is InterruptedException) return
            if (TransferState.ui.value.active) {
                TransferState.ui.value = TransferState.ui.value.copy(failed = true, active = true, isReceiving = true)
            }
            notifyResult("Receive failed", "Connection interrupted while receiving over $inRoute.", false)
        } finally {
            transferThread = null
            activeSocket = null
        }
    }

    // ---------- transfer ----------
    private fun runTextBatch(sharedText: String, gen: Int) {
        if (isCancelled(gen)) return
        TransferState.ui.value = TransferUi(0, active = true, isTextPush = true, currentFileName = "Clipboard / Link")
        transferThread = Thread.currentThread()
        try {
            val prefs = Prefs(this)
            val marker = if (prefs.openSharedLinks) "__QUICKPUSH_TEXT_OPEN__" else "__QUICKPUSH_TEXT_CLIP__"
            val markerBytes = marker.toByteArray(Charsets.UTF_8)
            val payloadBytes = sharedText.toByteArray(Charsets.UTF_8)
            connectToPc(gen).use { socket ->
                activeSocket = socket
                if (isCancelled(gen)) throw CancellationException("Cancelled")
                val out = socket.getOutputStream()
                val header = ByteBuffer.allocate(8 + 2 + markerBytes.size)
                    .putLong(payloadBytes.size.toLong())
                    .putShort(markerBytes.size.toShort())
                    .put(markerBytes)
                    .array()
                out.write(header)
                out.write(payloadBytes)
                out.flush()
                socket.shutdownOutput()
                try {
                    socket.soTimeout = 2000
                    socket.getInputStream().read()
                } catch (_: Exception) {
                }
            }
            if (isCancelled(gen)) return
            TransferState.ui.value = TransferUi(
                percent = 100,
                finished = true,
                active = true,
                route = route,
                isTextPush = true,
                currentFileName = "Copied"
            )
            val isUrl = sharedText.trim().contains(Regex("https?://\\S+"))
            val msg = if (isUrl && prefs.openSharedLinks) {
                "Link copied & opened via $route"
            } else {
                "Text copied to clipboard via $route"
            }
            notifyResult("Sent", msg, true)
        } catch (e: Throwable) {
            if (isCancelled(gen) || e is CancellationException || e is InterruptedException) return
            TransferState.ui.value = TransferUi(0, failed = true, active = true, isTextPush = true)
            notifyResult("Transfer failed", "Target device unreachable. Check Tailscale and target IP in Settings.", false)
        } finally {
            transferThread = null
            activeSocket = null
        }
    }

    private fun runBatch(uris: List<Uri>, paths: List<String>, wrapFolder: String?, gen: Int) {
        if (isCancelled(gen)) return
        TransferState.ui.value = TransferUi(0, active = true)
        transferThread = Thread.currentThread()
        try {
            val count = send(uris, paths, wrapFolder, gen)
            if (isCancelled(gen)) return
            val prev = TransferState.ui.value
            TransferState.ui.value = prev.copy(
                percent = 100,
                finished = true,
                active = true,
                etaSeconds = 0L,
                sentBytes = prev.totalBytes
            )
            notifyResult("Transfer complete", "Sent $count file" + (if (count == 1) "" else "s") + " via $route", true)
        } catch (e: Throwable) {
            if (isCancelled(gen) || e is CancellationException || e is InterruptedException) {
                return
            }
            TransferState.ui.value = TransferState.ui.value.copy(failed = true, active = true)
            val msg = if (e is ReceiverSaveFailed) {
                "The receiving device couldn't save every file (disk full?). Incomplete files were removed."
            } else {
                "Target device unreachable. Check Tailscale and target IP in Settings."
            }
            notifyResult("Transfer failed", msg, false)
        } finally {
            transferThread = null
            activeSocket = null
            readerThread = null
        }
    }

    private fun resolveUri(cr: ContentResolver, uri: Uri, gen: Int): Item {
        if (isCancelled(gen)) throw CancellationException("Cancelled")
        var name: String? = null
        var size = -1L
        try {
            cr.query(uri, null, null, null, null)?.use { c ->
                if (c.moveToFirst()) {
                    val ni = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    val si = c.getColumnIndex(OpenableColumns.SIZE)
                    if (ni >= 0) name = c.getString(ni)
                    if (si >= 0 && !c.isNull(si)) size = c.getLong(si)
                }
            }
        } catch (_: Exception) {
        }
        if (name.isNullOrBlank()) name = uri.lastPathSegment?.substringAfterLast('/') ?: "file"
        val item = Item(name = name!!, size = size, uri = uri)
        if (size < 0) {
            // Size unknown: spool to cache so the header carries an exact size.
            val tmp = File.createTempFile("push", ".tmp", cacheDir)
            try {
                cr.openInputStream(uri)!!.use { i -> tmp.outputStream().use { o -> i.copyTo(o) } }
                if (isCancelled(gen)) {
                    tmp.delete()
                    throw CancellationException("Cancelled")
                }
                item.size = tmp.length()
                item.temp = tmp
            } catch (t: Throwable) {
                tmp.delete()
                throw t
            }
        }
        return item
    }

    private fun resolvePaths(paths: List<String>, wrapFolder: String?, gen: Int): List<Item> {
        val out = ArrayList<Item>()
        val prefix = if (!wrapFolder.isNullOrBlank()) "$wrapFolder/" else ""
        for (raw in paths) {
            if (isCancelled(gen)) throw CancellationException("Cancelled")
            val root = File(raw)
            if (!root.exists()) continue
            if (root.isFile) {
                out += Item(name = prefix + root.name, size = root.length(), file = root)
            } else if (root.isDirectory) {
                val baseParent = root.parentFile ?: root
                root.walkTopDown()
                    .filter { it.isFile }
                    .forEach { f ->
                        if (isCancelled(gen)) throw CancellationException("Cancelled")
                        val rel = f.relativeTo(baseParent).invariantSeparatorsPath
                        out += Item(name = prefix + rel, size = f.length(), file = f)
                    }
            }
        }
        return out
    }

    /** Returns number of files sent. */
    private fun send(uris: List<Uri>, paths: List<String>, wrapFolder: String?, gen: Int): Int {
        val cr = contentResolver
        val items = ArrayList<Item>()
        try {
            for (u in uris) items += resolveUri(cr, u, gen)
            items += resolvePaths(paths, wrapFolder, gen)
            if (items.isEmpty()) throw IllegalStateException("Nothing to send")

            val total = items.sumOf { it.size }.coerceAtLeast(1L)
            val totalFilesCount = items.size
            var sent = 0L
            var lastPct = -1

            connectToPc(gen).use { socket ->
                activeSocket = socket
                if (isCancelled(gen)) throw CancellationException("Cancelled")
                val out = socket.getOutputStream()

                // Send batch metadata upfront so both the Windows HUD and Android receivers
                // know total size and file count immediately.
                val batchMarker = "__QUICKPUSH_BATCH__:$totalFilesCount".toByteArray(Charsets.UTF_8)
                val batchHead = ByteBuffer.allocate(8 + 2 + batchMarker.size)
                    .putLong(total)
                    .putShort(batchMarker.size.toShort())
                    .put(batchMarker)
                    .array()
                out.write(batchHead)

                val startNano = System.nanoTime()
                val firstFileName = items.firstOrNull()?.name?.substringAfterLast('/') ?: ""
                TransferState.ui.value = TransferUi(
                    percent = 0,
                    active = true,
                    route = route,
                    currentFileIndex = 1,
                    totalFiles = totalFilesCount,
                    currentFileName = firstFileName,
                    sentBytes = 0L,
                    totalBytes = total
                )

                // Pipeline: a reader thread pulls file data from storage into pooled buffers
                // while this thread pushes earlier buffers into the socket.
                val free = ArrayBlockingQueue<Chunk>(POOL)
                val full = ArrayBlockingQueue<Chunk>(POOL)
                repeat(POOL) { free.put(Chunk(ByteArray(MAX_CHUNK))) }
                val readerError = java.util.concurrent.atomic.AtomicReference<Throwable?>(null)
                chunkSize = MIN_CHUNK

                val reader = Thread {
                    try {
                        for ((idx, item) in items.withIndex()) {
                            if (isCancelled(gen) || Thread.currentThread().isInterrupted) break
                            val shortName = item.name.substringAfterLast('/')
                            val fileIdx = idx + 1
                            val nameBytes = item.name.toByteArray(Charsets.UTF_8)
                            val hc = free.take()
                            val header = ByteBuffer.wrap(hc.buf)
                                .putLong(item.size)
                                .putShort(nameBytes.size.toShort())
                                .put(nameBytes)
                            hc.len = header.position()
                            hc.payload = false
                            hc.fileIndex = fileIdx
                            hc.fileName = shortName
                            full.put(hc)

                            val input: InputStream = item.file?.inputStream()
                                ?: item.temp?.inputStream()
                                ?: item.uri?.let { cr.openInputStream(it) }
                                ?: throw IllegalStateException("Cannot open ${item.name}")
                            var remaining = item.size
                            input.use {
                                while (remaining > 0) {
                                    if (isCancelled(gen) || Thread.currentThread().isInterrupted) break
                                    val c = free.take()
                                    val want = minOf(chunkSize.toLong(), remaining).toInt()
                                    var got = 0
                                    // fill the chunk fully (streams may return short reads)
                                    while (got < want) {
                                        if (isCancelled(gen) || Thread.currentThread().isInterrupted) break
                                        val n = it.read(c.buf, got, want - got)
                                        if (n < 0) throw IllegalStateException("Unexpected EOF")
                                        got += n
                                    }
                                    if (isCancelled(gen) || Thread.currentThread().isInterrupted) break
                                    c.len = got
                                    c.payload = true
                                    c.fileIndex = fileIdx
                                    c.fileName = shortName
                                    remaining -= got
                                    full.put(c)
                                }
                            }
                            item.temp?.delete()
                        }
                        if (!isCancelled(gen) && !Thread.currentThread().isInterrupted) {
                            val end = free.take(); end.len = -1; full.put(end)
                        }
                    } catch (t: Throwable) {
                        readerError.set(t)
                        full.offer(Chunk(ByteArray(0)).also { it.len = -2 })
                    }
                }
                reader.isDaemon = true
                readerThread = reader
                reader.start()

                // Adaptive chunk size: aim for ~20 ms of data per chunk, so a USB 2.0 link
                // settles on small chunks and a USB 3 link on large ones.
                var winStart = System.nanoTime()
                var winBytes = 0L
                val rateTracker = RateTracker(startNano)
                var curIdx = 1
                var curName = firstFileName
                try {
                    while (true) {
                        if (isCancelled(gen)) throw CancellationException("Cancelled")
                        val c = full.take()
                        if (isCancelled(gen)) throw CancellationException("Cancelled")
                        if (c.len == -1) { free.put(c); break }
                        if (c.len == -2) throw IllegalStateException("Read failed", readerError.get())
                        if (c.fileIndex > 0) {
                            curIdx = c.fileIndex
                            curName = c.fileName
                        }
                        out.write(c.buf, 0, c.len)
                        if (c.payload) {
                            sent += c.len
                            winBytes += c.len
                            val now = System.nanoTime()
                            if (now - winStart >= 100_000_000L) {
                                val rate = winBytes * 1_000_000_000L / (now - winStart) // bytes/s
                                var target = MIN_CHUNK
                                while (target < MAX_CHUNK && target < rate / 50) target = target shl 1
                                chunkSize = target
                                winStart = now
                                winBytes = 0
                            }
                            val rateTick = rateTracker.onProgress(now, sent, total)
                            val pct = (sent * 100 / total).toInt().coerceIn(0, 100)
                            if ((pct != lastPct || rateTick) && !isCancelled(gen)) {
                                lastPct = pct
                                val elapsedMs = ((now - startNano) / 1_000_000L).coerceAtLeast(1L)
                                val nextUi = TransferUi(
                                    percent = pct,
                                    active = true,
                                    route = route,
                                    speedBytesPerSec = rateTracker.displayedSpeed,
                                    etaSeconds = rateTracker.displayedEta,
                                    currentFileIndex = curIdx,
                                    totalFiles = totalFilesCount,
                                    currentFileName = curName,
                                    sentBytes = sent,
                                    totalBytes = total,
                                    elapsedMillis = elapsedMs
                                )
                                TransferState.ui.value = nextUi
                                if (rateTick) notifyProgress(nextUi, gen)
                            }
                        }
                        free.put(c)
                    }
                } finally {
                    reader.interrupt()
                }
                if (isCancelled(gen)) throw CancellationException("Cancelled")
                out.flush()
                socket.shutdownOutput()
                // Wait for the receiver to close, so data is not cut off. Current receivers answer
                // 'D' (all saved) or 'E' (something was dropped); older ones just close.
                val ack = try {
                    socket.soTimeout = 10_000
                    socket.getInputStream().read()
                } catch (_: Exception) {
                    -1
                }
                if (ack == 'E'.code) throw ReceiverSaveFailed()
            }
            return items.size
        } finally {
            items.forEach { it.temp?.delete() }
        }
    }

    @Volatile private var chunkSize = MIN_CHUNK
    @Volatile private var route = "USB"

    /**
     * Decision tree: the USB tunnel (adb reverse on localhost:50505) first; if the PC daemon isn't
     * reachable through it, fall back to the target Tailscale IP from Settings (trying port 50506
     * for Android peers and port 50505 for the PC daemon).
     */
    private fun connectToPc(gen: Int): Socket {
        val prefs = Prefs(this)
        if (isCancelled(gen)) throw CancellationException("Cancelled")
        tryConnect("127.0.0.1", PORT, prefs.token, 1500, gen)?.let { route = "USB"; return it }
        if (isCancelled(gen)) throw CancellationException("Cancelled")
        val addr = prefs.pcAddress
        if (addr.isBlank()) throw IllegalStateException("No cable and no target address set")
        for (port in candidatePortsFor(addr, prefs)) {
            if (isCancelled(gen)) throw CancellationException("Cancelled")
            tryConnect(addr, port, prefs.token, 3500, gen)?.let { route = "Tailscale"; return it }
        }
        if (isCancelled(gen)) throw CancellationException("Cancelled")
        throw IllegalStateException("Target unreachable")
    }

    /** Connects, sends the secret and waits for the receiver's 'K' ack; null if anything fails. */
    private fun tryConnect(host: String, port: Int, token: String, timeoutMs: Int, gen: Int): Socket? {
        if (isCancelled(gen)) return null
        val s = Socket()
        activeSocket = s
        if (isCancelled(gen)) {
            try { s.close() } catch (_: Exception) {}
            return null
        }
        return try {
            s.sendBufferSize = SOCK_BUF
            s.connect(InetSocketAddress(host, port), timeoutMs)
            s.soTimeout = 3000
            val tb = token.toByteArray(Charsets.UTF_8)
            val out = s.getOutputStream()
            out.write(ByteBuffer.allocate(2 + tb.size).putShort(tb.size.toShort()).put(tb).array())
            out.flush()
            if (s.getInputStream().read() != 'K'.code) {
                s.close(); null
            } else {
                s.soTimeout = 0
                s
            }
        } catch (e: Exception) {
            try { s.close() } catch (_: Exception) {}
            null
        }
    }

    private class Chunk(val buf: ByteArray) {
        var len = 0
        var payload = false
        var fileIndex = 0
        var fileName = ""
    }

    companion object {
        const val EXTRA_PATHS = "extra_paths"
        const val EXTRA_WRAP_FOLDER = "extra_wrap_folder"
        const val EXTRA_SHARED_TEXT = "extra_shared_text"
        const val ACTION_CANCEL = "com.quickpush.app.ACTION_CANCEL"
        const val ACTION_INCOMING = "com.quickpush.app.ACTION_INCOMING"
        /** Sent by the PC daemon (`am start-foreground-service`) before streaming over USB. */
        const val ACTION_WAKE = "com.quickpush.app.ACTION_WAKE"
        private const val PORT = 50505
        const val PORT_PHONE = 50506
        private const val MIN_CHUNK = 256 * 1024
        private const val MAX_CHUNK = 1024 * 1024
        private const val POOL = 8
        private const val SOCK_BUF = 4 * 1024 * 1024
        private const val CH_PROGRESS = "transfer_progress"
        private const val CH_DONE = "transfer_done"
        private const val ID_PROGRESS = 1
        private const val ID_DONE = 2

        @Volatile private var activeInstance: TransferService? = null
        private val receiverStarted = AtomicBoolean(false)
        private val incomingConnections = ConcurrentLinkedQueue<IncomingConnection>()

        private val handshakeFailureCount = AtomicInteger(0)
        @Volatile private var handshakeLockoutUntilMs: Long = 0L
        private val installCodeFailureCount = AtomicInteger(0)
        @Volatile private var installCodeLockoutUntilMs: Long = 0L
        private const val MAX_AUTH_FAILURES = 5
        private const val HANDSHAKE_LOCKOUT_MS = 30_000L
        private const val INSTALL_CODE_LOCKOUT_MS = 60_000L

        private fun isHandshakeLockedOut(): Boolean =
            System.currentTimeMillis() < handshakeLockoutUntilMs

        private fun recordHandshakeFailure() {
            if (handshakeFailureCount.incrementAndGet() >= MAX_AUTH_FAILURES) {
                handshakeLockoutUntilMs = System.currentTimeMillis() + HANDSHAKE_LOCKOUT_MS
                handshakeFailureCount.set(0)
            }
        }

        private fun resetHandshakeFailures() {
            handshakeFailureCount.set(0)
        }

        private fun isInstallCodeLockedOut(): Boolean =
            System.currentTimeMillis() < installCodeLockoutUntilMs

        private fun recordInstallCodeFailure() {
            if (installCodeFailureCount.incrementAndGet() >= MAX_AUTH_FAILURES) {
                installCodeLockoutUntilMs = System.currentTimeMillis() + INSTALL_CODE_LOCKOUT_MS
                installCodeFailureCount.set(0)
            }
        }

        private fun resetInstallCodeFailures() {
            installCodeFailureCount.set(0)
        }

        private fun candidatePortsFor(host: String, prefs: Prefs): IntArray =
            if (host == "127.0.0.1") intArrayOf(PORT)
            else if (prefs.isPcHost(host)) intArrayOf(PORT, PORT_PHONE)
            else intArrayOf(PORT_PHONE, PORT)

        /** Loopback = PC over USB (`adb forward tcp:50506`), which the PC daemon still uses first. */
        private fun isAllowedPeer(addr: InetAddress?): Boolean =
            addr != null && (addr.isLoopbackAddress || isTailscalePeer(addr))

        private fun isTailscalePeer(addr: InetAddress?): Boolean {
            if (addr == null || addr.isLoopbackAddress) return false
            val raw = addr.address
            if (raw.size != 4) return false
            val b0 = raw[0].toInt() and 0xFF
            val b1 = raw[1].toInt() and 0xFF
            return b0 == 100 && (b1 in 64..127)
        }

        private fun readExactStatic(input: InputStream, n: Int): ByteArray? {
            val buf = ByteArray(n)
            var off = 0
            while (off < n) {
                val r = input.read(buf, off, n - off)
                if (r < 0) return null
                off += r
            }
            return buf
        }

        private fun handleAcceptedTailscaleSocket(appCtx: Context, client: Socket) {
            try {
                if (!isAllowedPeer(client.inetAddress) || isHandshakeLockedOut()) {
                    client.close()
                    return
                }
                client.soTimeout = 10_000
                val inp = client.getInputStream()
                val out = client.getOutputStream()
                val tlenBytes = readExactStatic(inp, 2) ?: run { client.close(); return }
                val tlen = ByteBuffer.wrap(tlenBytes).short.toInt() and 0xFFFF
                if (tlen == 0 || tlen > 512) {
                    recordHandshakeFailure()
                    client.close()
                    return
                }
                val providedBytes = readExactStatic(inp, tlen) ?: run { client.close(); return }
                val expectedToken = Prefs(appCtx).token.trim()
                if (expectedToken.isEmpty() || !MessageDigest.isEqual(providedBytes, expectedToken.toByteArray(Charsets.UTF_8))) {
                    recordHandshakeFailure()
                    client.close()
                    return
                }
                resetHandshakeFailures()
                out.write('K'.code)
                out.flush()

                // Read first frame header so background probeLink pings don't wake the ForegroundService
                val head = readExactStatic(inp, 8) ?: run { client.close(); return }
                val size = ByteBuffer.wrap(head).long
                val nlenBytes = readExactStatic(inp, 2) ?: run { client.close(); return }
                val nlen = ByteBuffer.wrap(nlenBytes).short.toInt() and 0xFFFF
                val nameBytes = readExactStatic(inp, nlen) ?: run { client.close(); return }
                val rawName = String(nameBytes, Charsets.UTF_8)

                if (rawName == "__QUICKPUSH_PHONE_CFG__") {
                    if (size in 1..4096) {
                        readExactStatic(inp, size.toInt())
                    }
                    client.close()
                    return
                }

                incomingConnections.offer(IncomingConnection(client, size, rawName))
                ContextCompat.startForegroundService(
                    appCtx,
                    Intent(appCtx, TransferService::class.java).setAction(ACTION_INCOMING)
                )
            } catch (_: Throwable) {
                try { client.close() } catch (_: Exception) {}
            }
        }

        fun ensureReceiverStarted(context: Context) {
            if (!receiverStarted.compareAndSet(false, true)) return
            val appCtx = context.applicationContext
            val t = Thread {
                while (true) {
                    try {
                        val srv = ServerSocket()
                        srv.reuseAddress = true
                        srv.receiveBufferSize = SOCK_BUF
                        srv.bind(InetSocketAddress(PORT_PHONE))
                        srv.use { server ->
                            while (true) {
                                val client = server.accept()
                                Thread {
                                    handleAcceptedTailscaleSocket(appCtx, client)
                                }.apply {
                                    isDaemon = true
                                    start()
                                }
                            }
                        }
                    } catch (_: Throwable) {
                        try { Thread.sleep(2000) } catch (_: Exception) {}
                    }
                }
            }
            t.isDaemon = true
            t.name = "QuickPush-TailscaleReceiver"
            t.start()
        }

        fun cancelNow(context: Context) {
            val inst = activeInstance
            if (inst != null) {
                inst.cancelTransfer()
            } else {
                TransferState.ui.value = TransferUi(cancelled = true, active = false)
                context.stopService(Intent(context, TransferService::class.java))
            }
        }

        private fun pingHostPort(host: String, port: Int, token: String, receiveFolder: String, timeoutMs: Int): Boolean {
            val s = Socket()
            return try {
                s.connect(InetSocketAddress(host, port), timeoutMs)
                s.soTimeout = timeoutMs
                val tb = token.toByteArray(Charsets.UTF_8)
                val out = s.getOutputStream()
                out.write(ByteBuffer.allocate(2 + tb.size).putShort(tb.size.toShort()).put(tb).array())
                out.flush()
                val ack = s.getInputStream().read() == 'K'.code
                if (ack) {
                    val marker = "__QUICKPUSH_PHONE_CFG__".toByteArray(Charsets.UTF_8)
                    val folderBytes = receiveFolder.toByteArray(Charsets.UTF_8)
                    val frame = ByteBuffer.allocate(8 + 2 + marker.size + folderBytes.size)
                        .putLong(folderBytes.size.toLong())
                        .putShort(marker.size.toShort())
                        .put(marker)
                        .put(folderBytes)
                        .array()
                    out.write(frame)
                    out.flush()
                }
                s.close()
                ack
            } catch (_: Exception) {
                try { s.close() } catch (_: Exception) {}
                false
            }
        }

        /** Lightweight check for the header indicator in FileBrowserScreen (also syncs receiveFolder to PC). */
        fun probeLink(context: Context): LinkStatus {
            val prefs = Prefs(context)
            val folder = prefs.receiveFolder
            if (pingHostPort("127.0.0.1", PORT, prefs.token, folder, 450)) return LinkStatus.USB
            val addr = prefs.pcAddress
            if (addr.isNotBlank()) {
                for (port in candidatePortsFor(addr, prefs)) {
                    if (pingHostPort(addr, port, prefs.token, folder, 1200)) return LinkStatus.WIFI
                }
            }
            return LinkStatus.OFFLINE
        }
    }
}
