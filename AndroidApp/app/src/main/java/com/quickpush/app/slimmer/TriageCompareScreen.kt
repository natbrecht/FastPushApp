package com.quickpush.app.slimmer

import android.graphics.BitmapFactory
import android.widget.VideoView
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.gestures.calculatePan
import androidx.compose.foundation.gestures.calculateZoom
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import kotlin.math.abs
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Slider
import androidx.compose.material3.SliderDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.draw.drawWithContent
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.clipRect
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import com.quickpush.app.CyclingLoader
import com.quickpush.app.GoldColors
import com.quickpush.app.GoldDark
import com.quickpush.app.GoldDeep
import com.quickpush.app.GoldLight
import com.quickpush.app.GoldMain
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.File
import java.util.Locale
import kotlin.math.roundToInt

private val CmpBg = Color(0xFF000000)
private val CmpCard = Color(0xFF0C0A05)
private val CmpPill = Color(0xFF141007)
private val CmpCream = Color(0xFFFFF9E6)
private val CmpMuted = Color(0xFFA69363)
private val CmpDim = Color(0xFF6B5D3B)
private val CmpGreen = Color(0xFF3DDC84)
private val CmpAmber = Color(0xFFFFB300)
private val CmpRed = Color(0xFFFF6B6B)

private enum class CompareMode(val label: String) {
    WIPE("Wipe"),
    FLIP("Hold / Tap"),
    SPLIT("Split")
}

private data class PreviewFrameMeta(
    val idx: Int,
    val sec: Double,
    val label: String,
    val origFile: File,
    val encFile: File
)

private data class PreviewBundleMeta(
    val width: Int,
    val height: Int,
    val hdr: String,
    val cq: Int?,
    val vmaf: Double?,
    val beforeBytes: Long,
    val afterBytes: Long,
    val frames: List<PreviewFrameMeta>,
    val clipFile: File?
)

private fun loadPreviewBundleMeta(jobId: Long): PreviewBundleMeta? {
    val dir = SlimmerState.previewDirForJob(jobId)
    val metaFile = File(dir, "meta.json")
    if (!metaFile.isFile) return null
    return try {
        val obj = JSONObject(metaFile.readText(Charsets.UTF_8))
        val framesArr = obj.optJSONArray("frames")
        val frames = ArrayList<PreviewFrameMeta>()
        if (framesArr != null) {
            for (i in 0 until framesArr.length()) {
                val f = framesArr.optJSONObject(i) ?: continue
                val origName = f.optString("origFile", "")
                val encName = f.optString("encFile", "")
                if (origName.isBlank() || encName.isBlank()) continue
                val of = File(dir, origName)
                val ef = File(dir, encName)
                if (of.isFile && ef.isFile) {
                    frames += PreviewFrameMeta(
                        idx = f.optInt("idx", i),
                        sec = f.optDouble("sec", 0.0),
                        label = f.optString("label", "#${i + 1}"),
                        origFile = of,
                        encFile = ef
                    )
                }
            }
        }
        val clipName = if (obj.isNull("clipFile")) "" else obj.optString("clipFile", "")
        val clipFile = clipName.takeIf { it.isNotBlank() }?.let { File(dir, it) }?.takeIf { it.isFile }
        PreviewBundleMeta(
            width = obj.optInt("width", 0),
            height = obj.optInt("height", 0),
            hdr = obj.optString("hdr", "sdr"),
            cq = if (obj.isNull("cq")) null else obj.optInt("cq"),
            vmaf = if (obj.isNull("vmaf")) null else obj.optDouble("vmaf"),
            beforeBytes = obj.optLong("beforeBytes", 0L),
            afterBytes = obj.optLong("afterBytes", 0L),
            frames = frames,
            clipFile = clipFile
        )
    } catch (_: Throwable) {
        null
    }
}

private fun decodePreviewBitmap(file: File): ImageBitmap? {
    return try {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.absolutePath, bounds)
        var sample = 1
        while (bounds.outWidth / sample > 3840 || bounds.outHeight / sample > 3840) {
            sample *= 2
        }
        val opts = BitmapFactory.Options().apply { inSampleSize = sample }
        BitmapFactory.decodeFile(file.absolutePath, opts)?.asImageBitmap()
    } catch (_: Throwable) {
        null
    }
}

private fun fmtSmartSize(bytes: Long): String {
    val gb = bytes.toDouble() / (1024.0 * 1024.0 * 1024.0)
    if (gb >= 1.0) return String.format(Locale.US, "%.2f GB", gb)
    val mb = bytes.toDouble() / (1024.0 * 1024.0)
    return String.format(Locale.US, "%.1f MB", mb)
}

@Composable
fun TriageCompareScreen(
    item: SlimmerTriageItem,
    goldBrush: Brush,
    onAction: (String) -> Unit,
    onBack: () -> Unit
) {
    BackHandler { onBack() }

    val bundle by produceState<PreviewBundleMeta?>(initialValue = null, key1 = item.id) {
        value = withContext(Dispatchers.IO) { loadPreviewBundleMeta(item.id) }
    }

    var selectedTab by remember(item.id) { mutableIntStateOf(0) } // 0..frames-1 or -1 for clip
    var mode by remember(item.id) { mutableStateOf(CompareMode.WIPE) }
    var wipeFraction by remember(item.id) { mutableFloatStateOf(0.5f) }
    var showEncodedInFlip by remember(item.id) { mutableStateOf(true) }
    var zoomScale by remember(item.id, selectedTab, mode) { mutableFloatStateOf(1f) }
    var panOffset by remember(item.id, selectedTab, mode) { mutableStateOf(Offset.Zero) }
    var confirmForceAccept by remember(item.id) { mutableStateOf(false) }

    LaunchedEffect(confirmForceAccept) {
        if (confirmForceAccept) {
            delay(4500)
            confirmForceAccept = false
        }
    }

    val activeFrame = bundle?.frames?.getOrNull(selectedTab)
    val framePair by produceState<Pair<ImageBitmap?, ImageBitmap?>?>(
        initialValue = null,
        key1 = activeFrame?.origFile?.absolutePath,
        key2 = activeFrame?.encFile?.absolutePath
    ) {
        val f = activeFrame
        if (f == null) {
            value = null
            return@produceState
        }
        value = withContext(Dispatchers.IO) {
            decodePreviewBitmap(f.origFile) to decodePreviewBitmap(f.encFile)
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(CmpBg)
            .statusBarsPadding()
            .navigationBarsPadding()
    ) {
        Column(modifier = Modifier.fillMaxSize()) {
            // ---------- Top Bar ----------
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 16.dp, vertical = 12.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = "VISUAL COMPARE",
                        style = TextStyle(
                            brush = goldBrush,
                            fontSize = 18.sp,
                            fontWeight = FontWeight.ExtraBold,
                            letterSpacing = 2.sp
                        )
                    )
                    Text(
                        text = item.name,
                        color = CmpCream,
                        fontSize = 13.sp,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.padding(top = 2.dp)
                    )
                }
                Spacer(modifier = Modifier.width(8.dp))
                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(50))
                        .background(CmpPill)
                        .border(1.dp, GoldDark.copy(alpha = 0.4f), RoundedCornerShape(50))
                        .clickable(onClick = onBack)
                        .padding(horizontal = 14.dp, vertical = 8.dp)
                ) {
                    Text("← Back", color = GoldLight, fontSize = 12.sp, fontWeight = FontWeight.SemiBold)
                }
            }

            // ---------- Metrics Strip ----------
            val b = bundle
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState())
                    .padding(horizontal = 16.dp, vertical = 2.dp),
                horizontalArrangement = Arrangement.spacedBy(10.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                val beforeB = b?.beforeBytes ?: item.before
                val afterB = b?.afterBytes ?: item.after
                if (afterB != null && afterB > 0L && beforeB > 0L) {
                    val pct = (((beforeB - afterB).toDouble() / beforeB.toDouble()) * 100.0).toInt()
                    val pctTxt = if (pct >= 0) "-$pct%" else "+${-pct}%"
                    MetricChip("${fmtSmartSize(beforeB)} → ${fmtSmartSize(afterB)} ($pctTxt)", CmpMuted)
                }
                val cqVal = b?.cq ?: item.cq
                if (cqVal != null) MetricChip("CQ $cqVal", GoldLight)
                val vmafVal = b?.vmaf ?: item.vmaf
                if (vmafVal != null) MetricChip(String.format(Locale.US, "VMAF %.1f", vmafVal), CmpAmber)
                if (b != null && b.width > 0 && b.height > 0) {
                    MetricChip("${b.width}×${b.height}", CmpMuted)
                }
                if (b != null && b.hdr != "sdr") {
                    MetricChip("${b.hdr.uppercase(Locale.US)} → SDR Preview", GoldMain)
                }
            }

            // ---------- Frame / Clip Selector ----------
            if (b != null) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState())
                        .padding(horizontal = 16.dp, vertical = 8.dp),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    val pctLabels = listOf("10%", "50%", "85%")
                    b.frames.forEachIndexed { idx, fm ->
                        val active = selectedTab == idx
                        val tag = pctLabels.getOrNull(idx) ?: "#${idx + 1}"
                        SelectorPill(
                            text = "$tag · ${fm.label}",
                            active = active,
                            accent = GoldMain,
                            onClick = { selectedTab = idx }
                        )
                    }
                    if (b.clipFile != null) {
                        SelectorPill(
                            text = "▶ Split Clip",
                            active = selectedTab == -1,
                            accent = CmpGreen,
                            onClick = { selectedTab = -1 }
                        )
                    }
                }
            }

            // ---------- Main Viewport ----------
            Box(
                modifier = Modifier
                    .weight(1f)
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp)
                    .clip(RoundedCornerShape(16.dp))
                    .background(Color(0xFF060503))
                    .border(1.dp, GoldDark.copy(alpha = 0.3f), RoundedCornerShape(16.dp)),
                contentAlignment = Alignment.Center
            ) {
                when {
                    b == null -> {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            CyclingLoader(Modifier.size(44.dp))
                            Spacer(modifier = Modifier.height(10.dp))
                            Text("Loading preview…", color = CmpMuted, fontSize = 13.sp)
                        }
                    }
                    selectedTab == -1 && b.clipFile != null -> {
                        SplitClipPlayer(clipFile = b.clipFile)
                    }
                    framePair == null -> {
                        Column(horizontalAlignment = Alignment.CenterHorizontally) {
                            CyclingLoader(Modifier.size(40.dp))
                            Spacer(modifier = Modifier.height(8.dp))
                            Text("Decoding 4K frame…", color = CmpMuted, fontSize = 12.sp)
                        }
                    }
                    else -> {
                        val origBmp = framePair?.first
                        val encBmp = framePair?.second
                        if (origBmp != null && encBmp != null) {
                            FrameComparisonCanvas(
                                origBmp = origBmp,
                                encBmp = encBmp,
                                mode = mode,
                                wipeFraction = wipeFraction,
                                onWipeChange = { wipeFraction = it.coerceIn(0.02f, 0.98f) },
                                showEncodedInFlip = showEncodedInFlip,
                                onToggleFlip = { showEncodedInFlip = it },
                                zoomScale = zoomScale,
                                panOffset = panOffset,
                                onTransform = { newZoom, newPan ->
                                    zoomScale = newZoom.coerceIn(1f, 6f)
                                    panOffset = if (zoomScale <= 1.02f) Offset.Zero else newPan
                                },
                                onDoubleTapZoom = {
                                    if (zoomScale > 1.2f) {
                                        zoomScale = 1f
                                        panOffset = Offset.Zero
                                    } else {
                                        zoomScale = 3f
                                    }
                                },
                                cqLabel = b.cq?.let { "AV1 CQ $it" } ?: "ENCODED"
                            )
                        } else {
                            Text("Preview frames unreadable", color = CmpRed, fontSize = 13.sp)
                        }
                    }
                }
            }

            // ---------- Mode & Zoom Controls (for Frame Mode) ----------
            if (b != null && selectedTab >= 0) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 16.dp, vertical = 8.dp),
                    verticalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    if (mode == CompareMode.WIPE) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            Text("ORIG", color = Color.White, fontSize = 10.sp, fontWeight = FontWeight.ExtraBold)
                            Slider(
                                value = wipeFraction,
                                onValueChange = { wipeFraction = it.coerceIn(0.02f, 0.98f) },
                                modifier = Modifier.weight(1f).height(26.dp),
                                colors = SliderDefaults.colors(
                                    thumbColor = GoldMain,
                                    activeTrackColor = GoldMain,
                                    inactiveTrackColor = GoldDark.copy(alpha = 0.35f)
                                )
                            )
                            Text("AV1", color = GoldMain, fontSize = 10.sp, fontWeight = FontWeight.ExtraBold)
                        }
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween
                    ) {
                        Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                            CompareMode.entries.forEach { m ->
                                SelectorPill(
                                    text = m.label,
                                    active = mode == m,
                                    accent = GoldLight,
                                    onClick = { mode = m }
                                )
                            }
                        }
                        SelectorPill(
                            text = if (zoomScale > 1.1f) String.format(Locale.US, "%.1f× Reset", zoomScale) else "1:1 Zoom 3×",
                            active = zoomScale > 1.1f,
                            accent = GoldMain,
                            onClick = {
                                if (zoomScale > 1.1f) {
                                    zoomScale = 1f
                                    panOffset = Offset.Zero
                                } else {
                                    zoomScale = 3f
                                }
                            }
                        )
                    }
                }
            }

            // ---------- Quick Decision Footer ----------
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(CmpCard)
                    .border(1.dp, GoldDark.copy(alpha = 0.25f), RoundedCornerShape(topStart = 18.dp, topEnd = 18.dp))
                    .padding(horizontal = 16.dp, vertical = 10.dp),
                verticalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    SelectorPill("↺ Retry", active = true, accent = CmpGreen) {
                        onAction("retry")
                        onBack()
                    }
                    if (item.canRetryLowerCq) {
                        val nextLow = maxOf(10, (item.cq ?: 24) - 4)
                        SelectorPill("Retry CQ $nextLow", active = true, accent = GoldMain) {
                            onAction("retry_lower_cq")
                            onBack()
                        }
                    }
                    if (item.canRetryHigherCq) {
                        val nextHigh = minOf(40, (item.cq ?: 24) + 4)
                        SelectorPill("Retry CQ $nextHigh", active = true, accent = GoldLight) {
                            onAction("retry_higher_cq")
                            onBack()
                        }
                    }
                    SelectorPill("Dismiss", active = false, accent = CmpMuted) {
                        onAction("dismiss")
                        onBack()
                    }
                }

                if (item.canForceAccept) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(RoundedCornerShape(10.dp))
                            .background(if (confirmForceAccept) CmpRed.copy(alpha = 0.22f) else CmpAmber.copy(alpha = 0.12f))
                            .border(
                                1.dp,
                                if (confirmForceAccept) CmpRed else CmpAmber.copy(alpha = 0.5f),
                                RoundedCornerShape(10.dp)
                            )
                            .clickable {
                                if (confirmForceAccept) {
                                    confirmForceAccept = false
                                    onAction("force_accept")
                                    onBack()
                                } else {
                                    confirmForceAccept = true
                                }
                            }
                            .padding(vertical = 9.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text(
                            text = if (confirmForceAccept) {
                                "Tap again to confirm: accept & push anyway"
                            } else {
                                "✓ Accept Anyway (bypass VMAF/size gate)"
                            },
                            color = if (confirmForceAccept) CmpRed else CmpAmber,
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Bold
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun FrameComparisonCanvas(
    origBmp: ImageBitmap,
    encBmp: ImageBitmap,
    mode: CompareMode,
    wipeFraction: Float,
    onWipeChange: (Float) -> Unit,
    showEncodedInFlip: Boolean,
    onToggleFlip: (Boolean) -> Unit,
    zoomScale: Float,
    panOffset: Offset,
    onTransform: (Float, Offset) -> Unit,
    onDoubleTapZoom: () -> Unit,
    cqLabel: String
) {
    if (mode == CompareMode.SPLIT) {
        val isPortrait = origBmp.height > origBmp.width
        val zoomMod = Modifier
            .fillMaxSize()
            .clipToBounds()
            .pointerInput(Unit) {
                detectTransformGestures { _, pan, zoom, _ ->
                    val nz = (zoomScale * zoom).coerceIn(1f, 6f)
                    val np = if (nz <= 1.02f) Offset.Zero else panOffset + pan
                    onTransform(nz, np)
                }
            }
            .pointerInput(Unit) {
                detectTapGestures(onDoubleTap = { onDoubleTapZoom() })
            }

        if (isPortrait) {
            Row(modifier = zoomMod, horizontalArrangement = Arrangement.spacedBy(2.dp)) {
                Box(modifier = Modifier.weight(1f).fillMaxHeight().clipToBounds()) {
                    Image(
                        bitmap = origBmp,
                        contentDescription = "Original",
                        contentScale = ContentScale.Fit,
                        modifier = Modifier.fillMaxSize().graphicsLayer(
                            scaleX = zoomScale,
                            scaleY = zoomScale,
                            translationX = panOffset.x,
                            translationY = panOffset.y
                        )
                    )
                    CornerBadge("ORIGINAL", Color.White, Modifier.align(Alignment.TopStart).padding(8.dp))
                }
                Box(modifier = Modifier.weight(1f).fillMaxHeight().clipToBounds()) {
                    Image(
                        bitmap = encBmp,
                        contentDescription = "Encoded",
                        contentScale = ContentScale.Fit,
                        modifier = Modifier.fillMaxSize().graphicsLayer(
                            scaleX = zoomScale,
                            scaleY = zoomScale,
                            translationX = panOffset.x,
                            translationY = panOffset.y
                        )
                    )
                    CornerBadge(cqLabel, GoldMain, Modifier.align(Alignment.TopEnd).padding(8.dp))
                }
            }
        } else {
            Column(modifier = zoomMod, verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Box(modifier = Modifier.weight(1f).fillMaxWidth().clipToBounds()) {
                    Image(
                        bitmap = origBmp,
                        contentDescription = "Original",
                        contentScale = ContentScale.Fit,
                        modifier = Modifier.fillMaxSize().graphicsLayer(
                            scaleX = zoomScale,
                            scaleY = zoomScale,
                            translationX = panOffset.x,
                            translationY = panOffset.y
                        )
                    )
                    CornerBadge("ORIGINAL", Color.White, Modifier.align(Alignment.TopStart).padding(8.dp))
                }
                Box(modifier = Modifier.weight(1f).fillMaxWidth().clipToBounds()) {
                    Image(
                        bitmap = encBmp,
                        contentDescription = "Encoded",
                        contentScale = ContentScale.Fit,
                        modifier = Modifier.fillMaxSize().graphicsLayer(
                            scaleX = zoomScale,
                            scaleY = zoomScale,
                            translationX = panOffset.x,
                            translationY = panOffset.y
                        )
                    )
                    CornerBadge(cqLabel, GoldMain, Modifier.align(Alignment.TopStart).padding(8.dp))
                }
            }
        }
        return
    }

    if (mode == CompareMode.FLIP) {
        Box(
            modifier = Modifier
                .fillMaxSize()
                .clipToBounds()
                .pointerInput(Unit) {
                    detectTransformGestures { _, pan, zoom, _ ->
                        val nz = (zoomScale * zoom).coerceIn(1f, 6f)
                        val np = if (nz <= 1.02f) Offset.Zero else panOffset + pan
                        onTransform(nz, np)
                    }
                }
                .pointerInput(Unit) {
                    awaitEachGesture {
                        awaitFirstDown(requireUnconsumed = false)
                        onToggleFlip(false) // Hold -> show Original
                        do {
                            val event = awaitPointerEvent()
                        } while (event.changes.any { it.pressed })
                        onToggleFlip(true) // Release -> back to Encoded
                    }
                }
                .pointerInput(Unit) {
                    detectTapGestures(onDoubleTap = { onDoubleTapZoom() })
                }
        ) {
            Image(
                bitmap = if (showEncodedInFlip) encBmp else origBmp,
                contentDescription = null,
                contentScale = ContentScale.Fit,
                modifier = Modifier
                    .fillMaxSize()
                    .graphicsLayer(
                        scaleX = zoomScale,
                        scaleY = zoomScale,
                        translationX = panOffset.x,
                        translationY = panOffset.y
                    )
            )
            CornerBadge(
                text = if (showEncodedInFlip) "$cqLabel (Hold for Original)" else "ORIGINAL",
                color = if (showEncodedInFlip) GoldMain else Color.White,
                modifier = Modifier.align(Alignment.TopStart).padding(10.dp)
            )
        }
        return
    }

    // WIPE mode: left = ORIGINAL, right = ENCODED
    BoxWithConstraints(
        modifier = Modifier
            .fillMaxSize()
            .clipToBounds()
            .pointerInput(zoomScale) {
                awaitEachGesture {
                    val down = awaitFirstDown(requireUnconsumed = false)
                    var curZoom = zoomScale
                    var curPan = panOffset
                    var dragging = false
                    val slop = viewConfiguration.touchSlop
                    while (true) {
                        val event = awaitPointerEvent()
                        val pressed = event.changes.filter { it.pressed }
                        if (pressed.isEmpty()) break
                        if (pressed.size >= 2) {
                            dragging = true
                            val zoomChange = event.calculateZoom()
                            val panChange = event.calculatePan()
                            curZoom = (curZoom * zoomChange).coerceIn(1f, 6f)
                            curPan = if (curZoom <= 1.02f) Offset.Zero else curPan + panChange
                            onTransform(curZoom, curPan)
                            pressed.forEach { it.consume() }
                        } else if (curZoom <= 1.02f) {
                            val ch = pressed[0]
                            if (!dragging && abs(ch.position.x - down.position.x) > slop) {
                                dragging = true
                            }
                            if (dragging) {
                                val w = size.width.toFloat().coerceAtLeast(1f)
                                onWipeChange(ch.position.x / w)
                                ch.consume()
                            }
                        } else {
                            val panChange = event.calculatePan()
                            if (!dragging && panChange.getDistance() > slop) {
                                dragging = true
                            }
                            if (dragging) {
                                curPan += panChange
                                onTransform(curZoom, curPan)
                                pressed[0].consume()
                            }
                        }
                    }
                }
            }
            .pointerInput(Unit) {
                detectTapGestures(onDoubleTap = { onDoubleTapZoom() })
            }
    ) {
        val density = LocalDensity.current
        val boxWidthPx = with(density) { maxWidth.toPx() }
        val splitX = (boxWidthPx * wipeFraction).roundToInt()
        val lineHalfPx = with(density) { 1.dp.toPx().roundToInt() }
        val handleHalfPx = with(density) { 16.dp.toPx().roundToInt() }

        // Right layer (Encoded)
        Image(
            bitmap = encBmp,
            contentDescription = "Encoded",
            contentScale = ContentScale.Fit,
            modifier = Modifier
                .fillMaxSize()
                .graphicsLayer(
                    scaleX = zoomScale,
                    scaleY = zoomScale,
                    translationX = panOffset.x,
                    translationY = panOffset.y
                )
        )

        // Left clipped layer (Original)
        Image(
            bitmap = origBmp,
            contentDescription = "Original",
            contentScale = ContentScale.Fit,
            modifier = Modifier
                .fillMaxSize()
                .drawWithContent {
                    clipRect(right = size.width * wipeFraction) {
                        this@drawWithContent.drawContent()
                    }
                }
                .graphicsLayer(
                    scaleX = zoomScale,
                    scaleY = zoomScale,
                    translationX = panOffset.x,
                    translationY = panOffset.y
                )
        )

        // Vertical gold divider + handle
        Canvas(
            modifier = Modifier
                .offset { IntOffset(splitX - lineHalfPx, 0) }
                .width(2.dp)
                .fillMaxHeight()
        ) {
            drawRect(color = GoldMain)
        }
        Box(
            modifier = Modifier
                .offset { IntOffset(splitX - handleHalfPx, 0) }
                .align(Alignment.CenterStart)
                .size(32.dp)
                .clip(CircleShape)
                .background(Color(0xE6141007))
                .border(1.5.dp, GoldMain, CircleShape),
            contentAlignment = Alignment.Center
        ) {
            Text("⇄", color = GoldLight, fontSize = 13.sp, fontWeight = FontWeight.Bold)
        }

        CornerBadge("ORIGINAL", Color.White, Modifier.align(Alignment.TopStart).padding(10.dp))
        CornerBadge(cqLabel, GoldMain, Modifier.align(Alignment.TopEnd).padding(10.dp))
    }
}

@Composable
private fun SplitClipPlayer(clipFile: File) {
    var videoViewRef by remember { mutableStateOf<VideoView?>(null) }
    var isPaused by remember { mutableStateOf(false) }

    DisposableEffect(clipFile.absolutePath) {
        onDispose {
            try {
                videoViewRef?.stopPlayback()
            } catch (_: Throwable) {
            }
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .clickable {
                val vv = videoViewRef ?: return@clickable
                if (vv.isPlaying) {
                    vv.pause()
                    isPaused = true
                } else {
                    vv.start()
                    isPaused = false
                }
            },
        contentAlignment = Alignment.Center
    ) {
        AndroidView(
            factory = { ctx ->
                VideoView(ctx).apply {
                    videoViewRef = this
                    setVideoPath(clipFile.absolutePath)
                    setOnPreparedListener { mp ->
                        mp.isLooping = true
                        start()
                    }
                }
            },
            modifier = Modifier.fillMaxSize()
        )
        CornerBadge(
            text = if (isPaused) "PAUSED · Tap to Play" else "4s SPLIT CLIP · Tap to Pause",
            color = if (isPaused) CmpAmber else CmpGreen,
            modifier = Modifier.align(Alignment.TopStart).padding(10.dp)
        )
    }
}

@Composable
private fun CornerBadge(text: String, color: Color, modifier: Modifier = Modifier) {
    Box(
        modifier = modifier
            .clip(RoundedCornerShape(8.dp))
            .background(Color(0xBB000000))
            .border(1.dp, color.copy(alpha = 0.55f), RoundedCornerShape(8.dp))
            .padding(horizontal = 8.dp, vertical = 4.dp)
    ) {
        Text(
            text = text,
            color = color,
            fontSize = 10.sp,
            fontWeight = FontWeight.ExtraBold,
            letterSpacing = 0.6.sp
        )
    }
}

@Composable
private fun MetricChip(text: String, color: Color) {
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(8.dp))
            .background(CmpPill)
            .border(1.dp, color.copy(alpha = 0.3f), RoundedCornerShape(8.dp))
            .padding(horizontal = 8.dp, vertical = 4.dp)
    ) {
        Text(text = text, color = color, fontSize = 11.sp, fontWeight = FontWeight.SemiBold)
    }
}

@Composable
private fun SelectorPill(
    text: String,
    active: Boolean,
    accent: Color,
    onClick: () -> Unit
) {
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(10.dp))
            .background(if (active) accent.copy(alpha = 0.22f) else CmpPill)
            .border(1.dp, accent.copy(alpha = if (active) 0.7f else 0.3f), RoundedCornerShape(10.dp))
            .clickable(onClick = onClick)
            .padding(horizontal = 10.dp, vertical = 6.dp)
    ) {
        Text(
            text = text,
            color = if (active) accent else CmpMuted,
            fontSize = 11.sp,
            fontWeight = FontWeight.Bold
        )
    }
}
