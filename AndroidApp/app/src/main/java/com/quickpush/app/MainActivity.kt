package com.quickpush.app

import android.Manifest
import android.content.ClipData
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.SystemClock
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest

class MainActivity : ComponentActivity() {

    private var hasStoragePermission by mutableStateOf(false)
    private var openedFromShare by mutableStateOf(false)
    private var openSlimmerRequested by mutableStateOf(false)
    private var openReceivedRequested by mutableStateOf(false)

    private val notifPermission =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    private val legacyStoragePermission =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) {
            hasStoragePermission = checkStoragePermission()
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        hasStoragePermission = checkStoragePermission()
        TransferService.ensureReceiverStarted(this)

        if (savedInstanceState == null) {
            openSlimmerRequested = intent.getBooleanExtra("open_slimmer", false)
            openReceivedRequested = intent.getBooleanExtra("open_received", false)
            val isShare = intent.action == Intent.ACTION_SEND || intent.action == Intent.ACTION_SEND_MULTIPLE
            openedFromShare = isShare
            if (intent.getBooleanExtra("incoming_transfer", false)) {
                openedFromShare = false
            }
            if (isShare) {
                if (!beginShare(intent)) return
            }
        }

        setContent {
            val ui by TransferState.ui.collectAsState()
            if (ui.active || openedFromShare) {
                TransferScreen(
                    onCancel = {
                        TransferService.cancelNow(this@MainActivity)
                        if (openedFromShare) {
                            finishAndRemoveTask()
                        }
                    },
                    onClose = { openReceived ->
                        if (openReceived) {
                            openReceivedRequested = true
                            openedFromShare = false
                        }
                        TransferState.ui.value = TransferUi(active = false)
                        if (!openReceived && openedFromShare) {
                            finishAndRemoveTask()
                        }
                    }
                )
            } else {
                FileBrowserScreen(
                    hasStoragePermission = hasStoragePermission,
                    onRequestStoragePermission = { requestStorageAccess() },
                    onPush = { paths, wrapFolder ->
                        openedFromShare = false
                        beginPaths(paths, wrapFolder)
                    },
                    openSlimmerInitially = openSlimmerRequested,
                    onSlimmerOpened = { openSlimmerRequested = false },
                    openReceivedInitially = openReceivedRequested,
                    onReceivedOpened = { openReceivedRequested = false }
                )
            }
        }
    }

    override fun onResume() {
        super.onResume()
        hasStoragePermission = checkStoragePermission()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (intent.getBooleanExtra("open_slimmer", false)) {
            openSlimmerRequested = true
        }
        if (intent.getBooleanExtra("open_received", false)) {
            openReceivedRequested = true
        }
        if (intent.getBooleanExtra("incoming_transfer", false)) {
            openedFromShare = false
        }
        val isShare = intent.action == Intent.ACTION_SEND || intent.action == Intent.ACTION_SEND_MULTIPLE
        if (isShare) {
            openedFromShare = true
            beginShare(intent)
        }
    }

    private fun checkStoragePermission(): Boolean =
        if (Build.VERSION.SDK_INT >= 30) {
            Environment.isExternalStorageManager()
        } else {
            ContextCompat.checkSelfPermission(this, Manifest.permission.READ_EXTERNAL_STORAGE) ==
                PackageManager.PERMISSION_GRANTED
        }

    private fun requestStorageAccess() {
        if (Build.VERSION.SDK_INT >= 30) {
            try {
                val i = Intent(
                    Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                    Uri.parse("package:$packageName")
                )
                startActivity(i)
            } catch (_: Exception) {
                startActivity(Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION))
            }
        } else {
            legacyStoragePermission.launch(Manifest.permission.READ_EXTERNAL_STORAGE)
        }
    }

    private fun ensureNotificationPermission() {
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED
        ) {
            notifPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
    }

    @Suppress("DEPRECATION")
    private fun extractUris(intent: Intent): List<Uri> = when (intent.action) {
        Intent.ACTION_SEND -> listOfNotNull(
            if (Build.VERSION.SDK_INT >= 33) intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
            else intent.getParcelableExtra<Uri>(Intent.EXTRA_STREAM)
        )
        Intent.ACTION_SEND_MULTIPLE ->
            (if (Build.VERSION.SDK_INT >= 33)
                intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri::class.java)
            else intent.getParcelableArrayListExtra<Uri>(Intent.EXTRA_STREAM)) ?: emptyList()
        else -> emptyList()
    }

    /** Hands shared Uris or shared text/URLs to the foreground service. Returns false if nothing to send. */
    private fun beginShare(intent: Intent): Boolean {
        val uris = extractUris(intent)
        if (uris.isEmpty()) {
            val sharedText = intent.getStringExtra(Intent.EXTRA_TEXT)?.takeIf { it.isNotBlank() }
            if (sharedText != null) {
                TransferState.ui.value = TransferUi(0, active = true, isTextPush = true, currentFileName = "Clipboard / Link")
                ensureNotificationPermission()
                val svc = Intent(this, TransferService::class.java).apply {
                    putExtra(TransferService.EXTRA_SHARED_TEXT, sharedText)
                }
                ContextCompat.startForegroundService(this, svc)
                return true
            }
            finishAndRemoveTask()
            return false
        }
        TransferState.ui.value = TransferUi(0, active = true)
        ensureNotificationPermission()

        val svc = Intent(this, TransferService::class.java)
        val clip = ClipData.newRawUri("files", uris[0])
        for (i in 1 until uris.size) clip.addItem(ClipData.Item(uris[i]))
        svc.clipData = clip
        svc.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        ContextCompat.startForegroundService(this, svc)
        return true
    }

    /** Hands selected file and folder paths from the built-in browser to the foreground service. */
    private fun beginPaths(paths: List<String>, wrapFolder: String?) {
        if (paths.isEmpty()) return
        TransferState.ui.value = TransferUi(0, active = true)
        ensureNotificationPermission()

        val svc = Intent(this, TransferService::class.java).apply {
            putStringArrayListExtra(TransferService.EXTRA_PATHS, ArrayList(paths))
            if (!wrapFolder.isNullOrBlank()) {
                putExtra(TransferService.EXTRA_WRAP_FOLDER, wrapFolder)
            }
        }
        ContextCompat.startForegroundService(this, svc)
    }
}

@Composable
private fun TransferScreen(onCancel: () -> Unit, onClose: (openReceived: Boolean) -> Unit) {
    val ui by TransferState.ui.collectAsState()
    val context = LocalContext.current
    val prefs = remember { Prefs(context) }
    val pos = prefs.telemetryPos

    LaunchedEffect(Unit) {
        TransferState.ui.collectLatest {
            if (it.cancelled) {
                onClose(false)
            } else if (it.finished) {
                delay(800)
                onClose(it.isReceiving && !it.isTextPush)
            } else if (it.failed) {
                delay(2000)
                onClose(false)
            }
        }
    }

    val progress by animateFloatAsState(ui.percent / 100f, tween(150), label = "progress")
    val goldH = Brush.horizontalGradient(GoldColors)

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(Color(0xFF000000))
            .pointerInput(Unit) {
                var tapCount = 0
                var lastTapUptime = 0L
                awaitEachGesture {
                    awaitFirstDown(requireUnconsumed = false)
                    val now = SystemClock.uptimeMillis()
                    if (now - lastTapUptime <= 500L) {
                        tapCount++
                    } else {
                        tapCount = 1
                    }
                    lastTapUptime = now
                    if (tapCount >= 3) {
                        tapCount = 0
                        onCancel()
                    }
                }
            }
            .statusBarsPadding()
            .navigationBarsPadding()
    ) {
        if (pos == TelemetryPos.TOP) {
            TelemetryBlock(
                ui = ui,
                prefs = prefs,
                modifier = Modifier
                    .align(Alignment.TopCenter)
                    .padding(top = 28.dp, start = 28.dp, end = 28.dp)
            )
        }

        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(32.dp),
            verticalArrangement = Arrangement.Center,
            horizontalAlignment = Alignment.CenterHorizontally
        ) {
            CyclingLoader(Modifier.size(200.dp))

            Text(
                text = "${ui.percent}%",
                style = TextStyle(
                    brush = Brush.linearGradient(GoldColors),
                    fontSize = 64.sp,
                    fontWeight = FontWeight.Bold
                ),
                modifier = Modifier.padding(top = 24.dp)
            )

            if (pos == TelemetryPos.ABOVE_BAR) {
                TelemetryBlock(
                    ui = ui,
                    prefs = prefs,
                    modifier = Modifier.padding(top = 18.dp, bottom = 2.dp)
                )
            }

            Box(
                modifier = Modifier
                    .padding(top = if (pos == TelemetryPos.ABOVE_BAR) 12.dp else 24.dp)
                    .fillMaxWidth()
                    .height(24.dp)
                    .clip(RoundedCornerShape(50))
                    .background(Color(0xFF1A1505))
                    .border(1.dp, GoldDark.copy(alpha = 0.5f), RoundedCornerShape(50))
            ) {
                Box(
                    modifier = Modifier
                        .fillMaxHeight()
                        .fillMaxWidth(progress.coerceIn(0f, 1f))
                        .clip(RoundedCornerShape(50))
                        .background(goldH)
                )
            }

            if (ui.failed) {
                Text(
                    text = "Transfer failed",
                    style = TextStyle(brush = goldH, fontSize = 18.sp),
                    modifier = Modifier.padding(top = 24.dp)
                )
            }
        }

        if (pos == TelemetryPos.BOTTOM) {
            TelemetryBlock(
                ui = ui,
                prefs = prefs,
                modifier = Modifier
                    .align(Alignment.BottomCenter)
                    .padding(bottom = 32.dp, start = 28.dp, end = 28.dp)
            )
        }
    }
}

@Composable
private fun TelemetryBlock(ui: TransferUi, prefs: Prefs, modifier: Modifier = Modifier) {
    val primaryParts = ArrayList<String>()
    if (ui.isReceiving) primaryParts += "RECEIVING"
    if (prefs.showRoute && ui.route.isNotBlank()) primaryParts += ui.route.uppercase()
    if (!ui.isTextPush) {
        if (prefs.showSpeed && ui.speedBytesPerSec > 0L) primaryParts += formatTelemetrySpeed(ui.speedBytesPerSec)
        if (prefs.showEta && ui.etaSeconds >= 0L) primaryParts += formatTelemetryEta(ui.etaSeconds)
        if (prefs.showElapsed && ui.elapsedMillis > 0L) primaryParts += formatTelemetryElapsed(ui.elapsedMillis)
    }

    val secondaryParts = ArrayList<String>()
    if (prefs.showFile) {
        if (ui.isTextPush && ui.currentFileName.isNotBlank()) {
            secondaryParts += ui.currentFileName
        } else if (ui.totalFiles > 0) {
            val counter = "${ui.currentFileIndex}/${ui.totalFiles}"
            secondaryParts += if (ui.currentFileName.isNotBlank()) "$counter · ${ui.currentFileName}" else counter
        }
    }
    if (!ui.isTextPush && prefs.showBytes && ui.totalBytes > 0L) {
        secondaryParts += "${formatTelemetryBytes(ui.sentBytes)} / ${formatTelemetryBytes(ui.totalBytes)}"
    }

    if (primaryParts.isEmpty() && secondaryParts.isEmpty()) return

    val goldBrush = Brush.linearGradient(GoldColors)
    Column(
        modifier = modifier.fillMaxWidth(),
        horizontalAlignment = Alignment.CenterHorizontally,
        verticalArrangement = Arrangement.spacedBy(4.dp)
    ) {
        if (primaryParts.isNotEmpty()) {
            Text(
                text = primaryParts.joinToString("   ·   "),
                style = TextStyle(
                    brush = goldBrush,
                    fontSize = 13.sp,
                    fontWeight = FontWeight.Light,
                    letterSpacing = 1.6.sp,
                    textAlign = TextAlign.Center
                ),
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
        }
        if (secondaryParts.isNotEmpty()) {
            Text(
                text = secondaryParts.joinToString("   ·   "),
                style = TextStyle(
                    color = GoldLight.copy(alpha = 0.78f),
                    fontSize = 12.sp,
                    fontWeight = FontWeight.Light,
                    letterSpacing = 0.8.sp,
                    textAlign = TextAlign.Center
                ),
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
        }
    }
}
