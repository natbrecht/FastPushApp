package com.quickpush.app.slimmer

import androidx.activity.compose.BackHandler
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.quickpush.app.CyclingLoader
import com.quickpush.app.GoldColors
import com.quickpush.app.GoldDark
import com.quickpush.app.GoldDeep
import com.quickpush.app.GoldLight
import com.quickpush.app.GoldMain
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

private val BgObsidian = Color(0xFF000000)
private val CardSurface = Color(0xFF0C0A05)
private val PillSurface = Color(0xFF141007)
private val TextCream = Color(0xFFFFF9E6)
private val TextMuted = Color(0xFFA69363)
private val TextDim = Color(0xFF6B5D3B)
private val SafeGreen = Color(0xFF3DDC84)
private val WarnAmber = Color(0xFFFFB300)
private val ErrorRed = Color(0xFFFF6B6B)

private fun formatGb(bytes: Long): String {
    val gb = bytes.toDouble() / (1024.0 * 1024.0 * 1024.0)
    return String.format(Locale.US, "%.2f GB", gb)
}

private fun formatSizeSmart(bytes: Long): String {
    val gb = bytes.toDouble() / (1024.0 * 1024.0 * 1024.0)
    if (gb >= 1.0) {
        return String.format(Locale.US, "%.2f GB", gb)
    }
    val mb = bytes.toDouble() / (1024.0 * 1024.0)
    return String.format(Locale.US, "%.1f MB", mb)
}

private fun formatTimestamp(epochSec: Long): String {
    if (epochSec <= 0L) return ""
    return try {
        val sdf = SimpleDateFormat("yyyy-MM-dd HH:mm", Locale.US)
        sdf.format(Date(epochSec * 1000L))
    } catch (_: Throwable) {
        ""
    }
}

private enum class TriageFilter(val stateKey: String?, val label: String) {
    ALL(null, "All"),
    NEEDS_REVIEW("NEEDS_REVIEW", "Review"),
    FAILED("FAILED", "Failed"),
    KEEP_ORIGINAL("KEEP_ORIGINAL", "Kept"),
    SKIPPED("SKIPPED", "Skipped")
}

@Composable
fun SlimmerScreen(onBack: () -> Unit) {
    val context = LocalContext.current
    LaunchedEffect(Unit) {
        SlimmerState.ensureInit(context)
    }

    var showFullHistory by remember { mutableStateOf(false) }
    var showTriage by remember { mutableStateOf(false) }
    var triageFilter by remember { mutableStateOf(TriageFilter.ALL) }

    BackHandler {
        when {
            showTriage -> showTriage = false
            showFullHistory -> showFullHistory = false
            else -> onBack()
        }
    }

    val st by SlimmerState.status.collectAsState()
    var nowMs by remember { mutableLongStateOf(System.currentTimeMillis()) }

    LaunchedEffect(Unit) {
        while (isActive) {
            nowMs = System.currentTimeMillis()
            delay(1000)
        }
    }

    val goldBrush = Brush.linearGradient(GoldColors)
    val goldHorizontal = Brush.horizontalGradient(GoldColors)

    if (showFullHistory) {
        SlimmerHistoryScreen(
            st = st,
            goldBrush = goldBrush,
            onBack = { showFullHistory = false }
        )
        return
    }

    if (showTriage) {
        SlimmerTriageScreen(
            st = st,
            goldBrush = goldBrush,
            activeFilter = triageFilter,
            onSelectFilter = { triageFilter = it },
            onBack = { showTriage = false }
        )
        return
    }

    val recentThresholdMs = if (st.session == "active") 120_000L else 25_000L
    val pcSeenRecently = st.lastReportWallMs > 0L && (nowMs - st.lastReportWallMs) < recentThresholdMs
    val usbStages = setOf("pulling", "pushing", "swapping")
    val anyUsbJobActive = st.activeJobs.any { it.stage in usbStages } || st.stage in usbStages
    val usbTransferActive = st.swapInProgress || st.indexInProgress ||
        (pcSeenRecently && st.session == "active" && anyUsbJobActive && (nowMs - st.lastReportWallMs) < 12_000L)

    val (pillText, pillColor) = when {
        !st.enabled && usbTransferActive -> "STOPPING USB…" to WarnAmber
        !st.enabled -> "PAUSED · OFF" to SafeGreen
        pcSeenRecently && st.session == "active" -> "ACTIVE" to GoldMain
        pcSeenRecently -> "IDLE" to GoldLight
        else -> "PC NOT SEEN" to TextDim
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(BgObsidian)
            .statusBarsPadding()
            .navigationBarsPadding()
    ) {
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(220.dp)
        ) {
            drawCircle(
                brush = Brush.radialGradient(
                    colors = listOf(GoldDark.copy(alpha = 0.16f), Color.Transparent),
                    center = Offset(size.width * 0.5f, 0f),
                    radius = size.width * 0.85f
                ),
                radius = size.width * 0.85f,
                center = Offset(size.width * 0.5f, 0f)
            )
        }

        Column(modifier = Modifier.fillMaxSize()) {
            // ---------- 1. Header ----------
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 20.dp, vertical = 14.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = "GALLERY SLIMMER",
                        style = TextStyle(
                            brush = goldBrush,
                            fontSize = 20.sp,
                            fontWeight = FontWeight.ExtraBold,
                            letterSpacing = 2.sp
                        )
                    )
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        modifier = Modifier.padding(top = 4.dp)
                    ) {
                        Box(
                            modifier = Modifier
                                .size(8.dp)
                                .clip(CircleShape)
                                .background(pillColor)
                        )
                        Text(
                            text = pillText,
                            color = pillColor,
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Bold,
                            letterSpacing = 0.8.sp
                        )
                        Text(
                            text = "· Camera & Quick Share → AV1",
                            color = TextDim,
                            fontSize = 12.sp
                        )
                    }
                }

                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(50))
                        .background(PillSurface)
                        .border(1.dp, GoldDark.copy(alpha = 0.4f), RoundedCornerShape(50))
                        .clickable(onClick = onBack)
                        .padding(horizontal = 14.dp, vertical = 8.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text(
                        text = "← Back",
                        color = GoldLight,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.SemiBold
                    )
                }
            }

            LazyColumn(
                modifier = Modifier.fillMaxSize(),
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp)
            ) {
                // ---------- 2. Active Video Parsing & Safe-Disconnect Toggle ----------
                item {
                    ParsingControlCard(
                        enabled = st.enabled,
                        usbTransferActive = usbTransferActive,
                        currentStage = st.stage,
                        onToggle = { newEnabled ->
                            SlimmerState.setEnabled(context, newEnabled)
                        }
                    )
                }

                // ---------- 3. Active Jobs Card (per-file bars) ----------
                item {
                    CurrentJobCard(
                        st = st,
                        pcSeenRecently = pcSeenRecently,
                        goldHorizontal = goldHorizontal
                    )
                }

                // ---------- 4. Totals Card ----------
                item {
                    TotalsCard(st = st, goldBrush = goldBrush)
                }

                // ---------- 5. Queue Card ----------
                item {
                    QueueCard(st = st)
                }

                // ---------- 5b. Triage Summary Card ----------
                val totalTriage = maxOf(st.triageCounts.values.sum(), st.triage.size)
                if (totalTriage > 0) {
                    item {
                        TriageSummaryCard(
                            st = st,
                            onOpenTriage = { filter ->
                                triageFilter = filter
                                showTriage = true
                            }
                        )
                    }
                }

                // ---------- 6. Errors List (if any) ----------
                if (st.errors.isNotEmpty()) {
                    item {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(top = 4.dp, start = 4.dp, end = 4.dp),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text(
                                text = "RECENT ALERTS / ERRORS (${st.errors.size})",
                                color = ErrorRed,
                                fontSize = 12.sp,
                                fontWeight = FontWeight.Bold,
                                letterSpacing = 1.sp
                            )
                            if (totalTriage > 0) {
                                Text(
                                    text = "Manage in Triage →",
                                    color = GoldLight,
                                    fontSize = 11.sp,
                                    fontWeight = FontWeight.SemiBold,
                                    modifier = Modifier
                                        .clip(RoundedCornerShape(8.dp))
                                        .clickable {
                                            triageFilter = TriageFilter.ALL
                                            showTriage = true
                                        }
                                        .padding(horizontal = 6.dp, vertical = 2.dp)
                                )
                            }
                        }
                    }
                    items(st.errors.take(10)) { err ->
                        val pendingAct = if (err.id > 0L) st.pendingTriageActions[err.id] else null
                        Column(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(14.dp))
                                .background(Color(0xFF1A0909))
                                .border(1.dp, ErrorRed.copy(alpha = 0.45f), RoundedCornerShape(14.dp))
                                .then(
                                    if (err.id > 0L) {
                                        Modifier.clickable {
                                            triageFilter = when (err.state) {
                                                "NEEDS_REVIEW" -> TriageFilter.NEEDS_REVIEW
                                                "FAILED" -> TriageFilter.FAILED
                                                else -> TriageFilter.ALL
                                            }
                                            showTriage = true
                                        }
                                    } else {
                                        Modifier
                                    }
                                )
                                .padding(horizontal = 14.dp, vertical = 10.dp),
                            verticalArrangement = Arrangement.spacedBy(6.dp)
                        ) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.SpaceBetween
                            ) {
                                Column(modifier = Modifier.weight(1f)) {
                                    if (err.name.isNotBlank()) {
                                        Text(
                                            text = err.name,
                                            color = TextCream,
                                            fontSize = 13.sp,
                                            fontWeight = FontWeight.Bold,
                                            maxLines = 1,
                                            overflow = TextOverflow.Ellipsis
                                        )
                                    }
                                    Text(
                                        text = formatTriageReason(err.msg),
                                        color = ErrorRed,
                                        fontSize = 12.sp
                                    )
                                }
                                if (err.state.isNotBlank()) {
                                    Spacer(modifier = Modifier.width(8.dp))
                                    Text(
                                        text = if (err.state == "NEEDS_REVIEW") "REVIEW" else err.state,
                                        color = if (err.state == "NEEDS_REVIEW") WarnAmber else ErrorRed,
                                        fontSize = 10.sp,
                                        fontWeight = FontWeight.ExtraBold
                                    )
                                }
                            }
                            if (err.id > 0L) {
                                Row(
                                    modifier = Modifier.fillMaxWidth(),
                                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                                    verticalAlignment = Alignment.CenterVertically
                                ) {
                                    if (pendingAct != null) {
                                        TriageActionPill(
                                            label = "QUEUED: ${triageActionLabel(pendingAct)}…",
                                            accent = WarnAmber,
                                            enabled = false,
                                            onClick = {}
                                        )
                                    } else {
                                        TriageActionPill(
                                            label = "↺ Retry",
                                            accent = SafeGreen,
                                            onClick = { SlimmerState.requestTriage(context, err.id, "retry") }
                                        )
                                        TriageActionPill(
                                            label = "Dismiss",
                                            accent = TextMuted,
                                            onClick = { SlimmerState.requestTriage(context, err.id, "dismiss") }
                                        )
                                    }
                                }
                            }
                        }
                    }
                }

                // ---------- 7. Recent List (limited to 10 + Show More button) ----------
                val activeRecent = st.recent.filter { it.state != "RESTORED" }
                item {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(top = 6.dp, start = 4.dp, end = 4.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        val shownCount = activeRecent.size.coerceAtMost(10)
                        val totalDone = maxOf(st.doneCount, activeRecent.size)
                        Text(
                            text = if (totalDone > 10) {
                                "RECENTLY SLIMMED (LAST $shownCount OF $totalDone)"
                            } else {
                                "RECENTLY SLIMMED ($totalDone)"
                            },
                            color = GoldDeep,
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Bold,
                            letterSpacing = 1.sp
                        )
                    }
                }

                if (st.recent.isEmpty()) {
                    item {
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(16.dp))
                                .background(CardSurface)
                                .border(1.dp, GoldDark.copy(alpha = 0.2f), RoundedCornerShape(16.dp))
                                .padding(20.dp),
                            contentAlignment = Alignment.Center
                        ) {
                            Text(
                                text = "No videos slimmed yet",
                                color = TextDim,
                                fontSize = 13.sp
                            )
                        }
                    }
                } else {
                    // Same name + second can repeat (Camera vs Quick Share copies); duplicate keys crash LazyColumn.
                    itemsIndexed(activeRecent.take(10), key = { idx, it -> "${it.id}_${it.name}_${it.ts}_$idx" }) { _, item ->
                        RecentVideoRow(item = item)
                    }

                    item {
                        val totalHistory = maxOf(st.doneCount, st.recent.size)
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(14.dp))
                                .background(PillSurface)
                                .border(1.dp, GoldMain.copy(alpha = 0.6f), RoundedCornerShape(14.dp))
                                .clickable { showFullHistory = true }
                                .padding(vertical = 13.dp, horizontal = 16.dp),
                            contentAlignment = Alignment.Center
                        ) {
                            Text(
                                text = if (totalHistory > 10) {
                                    "SHOW MORE  ·  COMPLETE HISTORY ($totalHistory VIDEOS) →"
                                } else {
                                    "SHOW COMPLETE HISTORY ($totalHistory VIDEOS) →"
                                },
                                color = GoldLight,
                                fontSize = 12.sp,
                                fontWeight = FontWeight.ExtraBold,
                                letterSpacing = 0.9.sp
                            )
                        }
                    }
                }

                item {
                    Spacer(modifier = Modifier.height(24.dp))
                }
            }
        }
    }
}

@Composable
private fun SlimmerHistoryScreen(
    st: SlimmerStatus,
    goldBrush: Brush,
    onBack: () -> Unit
) {
    val context = LocalContext.current
    val totalCount = st.recent.size
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(BgObsidian)
            .statusBarsPadding()
            .navigationBarsPadding()
    ) {
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(220.dp)
        ) {
            drawCircle(
                brush = Brush.radialGradient(
                    colors = listOf(GoldDark.copy(alpha = 0.16f), Color.Transparent),
                    center = Offset(size.width * 0.5f, 0f),
                    radius = size.width * 0.85f
                ),
                radius = size.width * 0.85f,
                center = Offset(size.width * 0.5f, 0f)
            )
        }

        Column(modifier = Modifier.fillMaxSize()) {
            // Header
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 20.dp, vertical = 14.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = "COMPLETE HISTORY",
                        style = TextStyle(
                            brush = goldBrush,
                            fontSize = 20.sp,
                            fontWeight = FontWeight.ExtraBold,
                            letterSpacing = 2.sp
                        )
                    )
                    Text(
                        text = "${maxOf(st.doneCount, totalCount)} slimmed videos · Full breakdown",
                        color = TextMuted,
                        fontSize = 12.sp,
                        modifier = Modifier.padding(top = 4.dp)
                    )
                }

                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(50))
                        .background(PillSurface)
                        .border(1.dp, GoldDark.copy(alpha = 0.4f), RoundedCornerShape(50))
                        .clickable(onClick = onBack)
                        .padding(horizontal = 14.dp, vertical = 8.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text(
                        text = "← Back",
                        color = GoldLight,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.SemiBold
                    )
                }
            }

            LazyColumn(
                modifier = Modifier.fillMaxSize(),
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
                verticalArrangement = Arrangement.spacedBy(10.dp)
            ) {
                item {
                    TotalsCard(st = st, goldBrush = goldBrush)
                }

                item {
                    Text(
                        text = "ALL SLIMMED VIDEOS ($totalCount)",
                        color = GoldDeep,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.Bold,
                        letterSpacing = 1.sp,
                        modifier = Modifier.padding(top = 6.dp, start = 4.dp)
                    )
                }

                itemsIndexed(st.recent, key = { idx, it -> "${it.name}_${it.ts}_$idx" }) { index, item ->
                    val rankNumber = totalCount - index
                    val isReverting = item.id in st.pendingRevertIds ||
                        st.activeJobs.any { it.stage == "reverting" && it.name == item.name }
                    FullHistoryVideoCard(
                        rankNumber = rankNumber,
                        item = item,
                        isReverting = isReverting,
                        onRevert = { SlimmerState.requestRevert(context, item.id) }
                    )
                }

                item {
                    Spacer(modifier = Modifier.height(24.dp))
                }
            }
        }
    }
}

@Composable
private fun FullHistoryVideoCard(
    rankNumber: Int,
    item: SlimmerRecentItem,
    isReverting: Boolean,
    onRevert: () -> Unit
) {
    val savedBytes = (item.before - item.after).coerceAtLeast(0L)
    val savedPct = if (item.before > 0L) {
        ((savedBytes.toDouble() / item.before.toDouble()) * 100.0).toInt()
    } else {
        0
    }
    val tsFormatted = formatTimestamp(item.ts)
    val isRestored = item.state == "RESTORED"
    var confirmRevert by remember(item.id, item.name) { mutableStateOf(false) }

    LaunchedEffect(confirmRevert) {
        if (confirmRevert) {
            delay(4500)
            confirmRevert = false
        }
    }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(16.dp))
            .background(CardSurface)
            .border(
                1.dp,
                when {
                    isRestored -> SafeGreen.copy(alpha = 0.35f)
                    isReverting -> WarnAmber.copy(alpha = 0.55f)
                    else -> GoldDark.copy(alpha = 0.25f)
                },
                RoundedCornerShape(16.dp)
            )
            .padding(horizontal = 15.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                modifier = Modifier.weight(1f)
            ) {
                Text(
                    text = "#$rankNumber",
                    color = GoldDeep,
                    fontSize = 12.sp,
                    fontWeight = FontWeight.ExtraBold
                )
                Text(
                    text = item.name,
                    color = TextCream,
                    fontSize = 14.sp,
                    fontWeight = FontWeight.Bold,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }

            Box(
                modifier = Modifier
                    .clip(RoundedCornerShape(8.dp))
                    .background(if (isRestored) SafeGreen.copy(alpha = 0.15f) else Color(0xFF211906))
                    .border(
                        1.dp,
                        if (isRestored) SafeGreen.copy(alpha = 0.5f) else GoldMain.copy(alpha = 0.45f),
                        RoundedCornerShape(8.dp)
                    )
                    .padding(horizontal = 8.dp, vertical = 3.dp)
            ) {
                Text(
                    text = if (isRestored) "ORIGINAL" else "-$savedPct%",
                    color = if (isRestored) SafeGreen else GoldLight,
                    fontSize = 12.sp,
                    fontWeight = FontWeight.ExtraBold
                )
            }
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically
        ) {
            StatMiniColumn("Original", "${formatSizeSmart(item.before)} (${formatGb(item.before)})")
            StatMiniColumn("Encoded", "${formatSizeSmart(item.after)} (${formatGb(item.after)})")
            StatMiniColumn("Saved", if (isRestored) "0.0 MB (Reverted)" else "-${formatSizeSmart(savedBytes)}")
        }

        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(top = 2.dp),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(
                text = if (tsFormatted.isNotEmpty()) "Slimmed: $tsFormatted" else "",
                color = TextDim,
                fontSize = 11.sp
            )

            when {
                isRestored -> {
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(8.dp))
                            .background(SafeGreen.copy(alpha = 0.14f))
                            .border(1.dp, SafeGreen.copy(alpha = 0.5f), RoundedCornerShape(8.dp))
                            .padding(horizontal = 10.dp, vertical = 5.dp)
                    ) {
                        Text(
                            text = "✓ RESTORED TO ORIGINAL",
                            color = SafeGreen,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.ExtraBold
                        )
                    }
                }
                isReverting -> {
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(8.dp))
                            .background(WarnAmber.copy(alpha = 0.16f))
                            .border(1.dp, WarnAmber.copy(alpha = 0.65f), RoundedCornerShape(8.dp))
                            .padding(horizontal = 10.dp, vertical = 5.dp)
                    ) {
                        Text(
                            text = "REVERTING TO ORIGINAL…",
                            color = WarnAmber,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.ExtraBold
                        )
                    }
                }
                confirmRevert -> {
                    Row(
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(8.dp))
                                .background(PillSurface)
                                .border(1.dp, TextDim.copy(alpha = 0.5f), RoundedCornerShape(8.dp))
                                .clickable { confirmRevert = false }
                                .padding(horizontal = 9.dp, vertical = 5.dp)
                        ) {
                            Text(
                                text = "Cancel",
                                color = TextMuted,
                                fontSize = 11.sp,
                                fontWeight = FontWeight.SemiBold
                            )
                        }
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(8.dp))
                                .background(Color(0xFF2B1109))
                                .border(1.dp, ErrorRed.copy(alpha = 0.85f), RoundedCornerShape(8.dp))
                                .clickable {
                                    confirmRevert = false
                                    onRevert()
                                }
                                .padding(horizontal = 10.dp, vertical = 5.dp)
                        ) {
                            Text(
                                text = "CONFIRM REVERT?",
                                color = ErrorRed,
                                fontSize = 11.sp,
                                fontWeight = FontWeight.ExtraBold
                            )
                        }
                    }
                }
                item.id > 0L -> {
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(8.dp))
                            .background(PillSurface)
                            .border(1.dp, GoldDark.copy(alpha = 0.55f), RoundedCornerShape(8.dp))
                            .clickable { confirmRevert = true }
                            .padding(horizontal = 10.dp, vertical = 5.dp)
                    ) {
                        Text(
                            text = "↺ Revert to Original",
                            color = GoldLight,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Bold
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun ParsingControlCard(
    enabled: Boolean,
    usbTransferActive: Boolean,
    currentStage: String,
    onToggle: (Boolean) -> Unit
) {
    val borderColor by animateColorAsState(
        targetValue = when {
            !enabled && usbTransferActive -> WarnAmber
            !enabled -> SafeGreen
            else -> GoldMain
        },
        animationSpec = tween(200),
        label = "ctrlBorder"
    )
    val cardBg by animateColorAsState(
        targetValue = when {
            !enabled && usbTransferActive -> Color(0xFF1F1605)
            !enabled -> Color(0xFF07170E)
            else -> Color(0xFF141006)
        },
        animationSpec = tween(200),
        label = "ctrlBg"
    )

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(18.dp))
            .background(cardBg)
            .border(1.5.dp, borderColor.copy(alpha = 0.75f), RoundedCornerShape(18.dp))
            .clickable { onToggle(!enabled) }
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = if (enabled) "ACTIVE VIDEO PARSING: ON" else "ACTIVE VIDEO PARSING: OFF",
                    color = if (enabled) GoldLight else borderColor,
                    fontSize = 15.sp,
                    fontWeight = FontWeight.ExtraBold,
                    letterSpacing = 0.8.sp
                )
                val subtitle = when {
                    !enabled && usbTransferActive ->
                        "Finishing current USB step ($currentStage)… Wait a moment before unplugging."
                    !enabled ->
                        "SAFE TO DISCONNECT USB — Parsing & phone writes are paused. You can unplug safely."
                    usbTransferActive ->
                        "USB transfer active ($currentStage). Turn OFF before unplugging your phone."
                    else ->
                        "Automatic 4K@60 video indexing & slimming is enabled when connected to PC."
                }
                Text(
                    text = subtitle,
                    color = if (!enabled && !usbTransferActive) SafeGreen.copy(alpha = 0.9f) else TextMuted,
                    fontSize = 12.sp,
                    modifier = Modifier.padding(top = 4.dp)
                )
            }

            Spacer(modifier = Modifier.width(12.dp))

            Box(
                modifier = Modifier
                    .clip(RoundedCornerShape(12.dp))
                    .background(
                        if (enabled) Color(0xFF2B2109) else SafeGreen.copy(alpha = 0.2f)
                    )
                    .border(
                        1.dp,
                        if (enabled) GoldMain else SafeGreen,
                        RoundedCornerShape(12.dp)
                    )
                    .padding(horizontal = 14.dp, vertical = 10.dp),
                contentAlignment = Alignment.Center
            ) {
                Text(
                    text = if (enabled) "TURN OFF" else "TURN ON",
                    color = if (enabled) GoldLight else SafeGreen,
                    fontSize = 12.sp,
                    fontWeight = FontWeight.ExtraBold,
                    letterSpacing = 0.8.sp
                )
            }
        }
    }
}

@Composable
private fun CurrentJobCard(
    st: SlimmerStatus,
    pcSeenRecently: Boolean,
    goldHorizontal: Brush
) {
    val activeJobs = st.activeJobs
    val isActiveJob = st.enabled && pcSeenRecently && st.session == "active" && activeJobs.isNotEmpty()

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(18.dp))
            .background(CardSurface)
            .border(
                width = 1.dp,
                brush = if (isActiveJob) goldHorizontal else SolidColor(GoldDark.copy(alpha = 0.28f)),
                shape = RoundedCornerShape(18.dp)
            )
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = if (isActiveJob) "ACTIVE JOBS (${activeJobs.size})" else "CURRENT JOB",
                    color = GoldDeep,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.Bold,
                    letterSpacing = 1.2.sp
                )
                val mainTitle = when {
                    !st.enabled -> "Paused by user"
                    isActiveJob && activeJobs.size == 1 -> "Processing 1 file on PC"
                    isActiveJob -> "Processing ${activeJobs.size} files in parallel"
                    pcSeenRecently -> "Idle — waiting for eligible videos"
                    else -> "Waiting for PC connection over USB"
                }
                Text(
                    text = mainTitle,
                    color = TextCream,
                    fontSize = 16.sp,
                    fontWeight = FontWeight.Bold,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.padding(top = 2.dp)
                )
                if (!isActiveJob) {
                    val stageText = when {
                        !st.enabled -> "No new videos will be pulled or overwritten"
                        else -> "Connect USB with QuickPush daemon running on PC"
                    }
                    Text(
                        text = stageText,
                        color = TextMuted,
                        fontSize = 12.sp,
                        modifier = Modifier.padding(top = 2.dp)
                    )
                }
            }

            if (isActiveJob) {
                Spacer(modifier = Modifier.width(12.dp))
                CyclingLoader(modifier = Modifier.size(44.dp))
            }
        }

        if (isActiveJob) {
            Column(
                modifier = Modifier.fillMaxWidth(),
                verticalArrangement = Arrangement.spacedBy(10.dp)
            ) {
                for (job in activeJobs) {
                    key(job.slot) {
                        ActiveJobProgressBarRow(
                            job = job,
                            goldHorizontal = goldHorizontal
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun ActiveJobProgressBarRow(
    job: SlimmerActiveJob,
    goldHorizontal: Brush
) {
    val progress by animateFloatAsState(
        targetValue = (job.pct.coerceIn(0, 100)) / 100f,
        animationSpec = tween(250),
        label = "jobPct_${job.slot}"
    )

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(12.dp))
            .background(Color(0xFF141007))
            .border(1.dp, GoldDark.copy(alpha = 0.35f), RoundedCornerShape(12.dp))
            .padding(horizontal = 12.dp, vertical = 10.dp),
        verticalArrangement = Arrangement.spacedBy(6.dp)
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(6.dp),
                modifier = Modifier.weight(1f)
            ) {
                Text(
                    text = job.name,
                    color = TextCream,
                    fontSize = 13.sp,
                    fontWeight = FontWeight.Bold,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }
            Spacer(modifier = Modifier.width(8.dp))
            Text(
                text = "${job.stage.uppercase(Locale.US)} · ${job.pct}%",
                color = GoldLight,
                fontSize = 12.sp,
                fontWeight = FontWeight.ExtraBold
            )
        }

        if (job.detail.isNotBlank()) {
            Text(
                text = job.detail,
                color = TextMuted,
                fontSize = 11.sp,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
        }

        Box(
            modifier = Modifier
                .fillMaxWidth()
                .height(10.dp)
                .clip(RoundedCornerShape(50))
                .background(Color(0xFF1E1706))
                .border(1.dp, GoldDark.copy(alpha = 0.45f), RoundedCornerShape(50))
        ) {
            Box(
                modifier = Modifier
                    .fillMaxHeight()
                    .fillMaxWidth(progress.coerceIn(0.03f, 1f))
                    .clip(RoundedCornerShape(50))
                    .background(goldHorizontal)
            )
        }
    }
}

@Composable
private fun TotalsCard(st: SlimmerStatus, goldBrush: Brush) {
    val savedBytes = (st.bytesBefore - st.bytesAfter).coerceAtLeast(0L)
    val ratioPct = if (st.bytesBefore > 0L) {
        ((savedBytes.toDouble() / st.bytesBefore.toDouble()) * 100.0).toInt()
    } else {
        0
    }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(18.dp))
            .background(CardSurface)
            .border(1.dp, GoldDark.copy(alpha = 0.28f), RoundedCornerShape(18.dp))
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        Text(
            text = "TOTAL SPACE SAVED",
            color = GoldDeep,
            fontSize = 11.sp,
            fontWeight = FontWeight.Bold,
            letterSpacing = 1.2.sp
        )

        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.Bottom,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Text(
                text = formatGb(savedBytes),
                style = TextStyle(
                    brush = goldBrush,
                    fontSize = 30.sp,
                    fontWeight = FontWeight.ExtraBold
                )
            )
            Text(
                text = if (st.bytesBefore > 0L) "-$ratioPct% avg reduction" else "0% reduction",
                color = GoldLight,
                fontSize = 13.sp,
                fontWeight = FontWeight.SemiBold
            )
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            StatMiniColumn("Videos Done", "${st.doneCount}")
            StatMiniColumn("Before", formatGb(st.bytesBefore))
            StatMiniColumn("After", formatGb(st.bytesAfter))
        }
    }
}

@Composable
private fun StatMiniColumn(label: String, value: String) {
    Column {
        Text(text = label, color = TextDim, fontSize = 11.sp)
        Text(
            text = value,
            color = TextCream,
            fontSize = 13.sp,
            fontWeight = FontWeight.Bold,
            modifier = Modifier.padding(top = 2.dp)
        )
    }
}

@Composable
private fun QueueCard(st: SlimmerStatus) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(18.dp))
            .background(CardSurface)
            .border(1.dp, GoldDark.copy(alpha = 0.28f), RoundedCornerShape(18.dp))
            .padding(16.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Column {
            Text(
                text = "REMAINING QUEUE",
                color = GoldDeep,
                fontSize = 11.sp,
                fontWeight = FontWeight.Bold,
                letterSpacing = 1.2.sp
            )
            Text(
                text = "${st.queueCount} qualifying video" + if (st.queueCount == 1) "" else "s",
                color = TextCream,
                fontSize = 15.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(top = 3.dp)
            )
        }

        Text(
            text = formatGb(st.queueBytes),
            color = GoldMain,
            fontSize = 16.sp,
            fontWeight = FontWeight.ExtraBold
        )
    }
}

@Composable
private fun RecentVideoRow(item: SlimmerRecentItem) {
    val savedPct = if (item.before > 0L) {
        (((item.before - item.after).toDouble() / item.before.toDouble()) * 100.0).toInt()
    } else {
        0
    }
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(14.dp))
            .background(CardSurface)
            .border(1.dp, GoldDark.copy(alpha = 0.2f), RoundedCornerShape(14.dp))
            .padding(horizontal = 14.dp, vertical = 11.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = item.name,
                color = TextCream,
                fontSize = 14.sp,
                fontWeight = FontWeight.SemiBold,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
            Text(
                text = "${formatSizeSmart(item.before)} → ${formatSizeSmart(item.after)}",
                color = TextMuted,
                fontSize = 12.sp,
                modifier = Modifier.padding(top = 2.dp)
            )
        }
        Spacer(modifier = Modifier.width(8.dp))
        Text(
            text = "-$savedPct%",
            color = GoldMain,
            fontSize = 13.sp,
            fontWeight = FontWeight.Bold
        )
    }
}

private fun triageCountForState(st: SlimmerStatus, stateKey: String): Int {
    val reported = st.triageCounts[stateKey] ?: 0
    val listCount = st.triage.count { it.state == stateKey }
    return maxOf(reported, listCount)
}

private fun triageActionLabel(action: String): String = when (action) {
    "retry" -> "Retry"
    "retry_lower_cq" -> "Lower CQ Retry"
    "retry_higher_cq" -> "Higher CQ Retry"
    "force_accept" -> "Accept"
    "preview" -> "Prepare Preview"
    "dismiss" -> "Dismiss"
    "dismiss_state" -> "Dismiss All"
    else -> action
}

private fun formatTriageReason(reason: String): String {
    val clean = reason.trim()
    if (clean.isEmpty()) return "Needs attention"
    val idx = clean.indexOf(':')
    val code = if (idx > 0) clean.substring(0, idx) else clean
    val detail = if (idx > 0 && idx + 1 < clean.length) clean.substring(idx + 1) else ""
    return when {
        code == "low_vmaf" -> "Visual quality below gate (VMAF $detail)"
        code == "vmaf_error" -> "VMAF quality check failed ($detail)"
        code == "saving_below_min" || code == "saving_too_low" -> "Savings below minimum threshold ($detail)"
        code == "not_smaller" -> "Encoded output was not smaller than original"
        code.startsWith("metadata_diff") -> "Metadata tags differed from original ($clean)"
        code.startsWith("decode_error") -> "Encoded video failed full decode verification"
        code.startsWith("video_packet_count_mismatch") -> "Video frame/packet count did not match original ($detail)"
        code.startsWith("audio_packet_count_mismatch") || code.startsWith("packet_count_mismatch") -> "Audio packet count did not match original ($detail)"
        code.startsWith("video_duration_diff") || code.startsWith("format_duration_diff") -> "Output duration differed from original ($detail)"
        code.startsWith("dim_mismatch") -> "Resolution did not match original ($detail)"
        code.startsWith("color_mismatch") -> "Color / HDR metadata tags differed"
        code == "extra_streams_present" -> "Unexpected extra tracks present in encoded output"
        code == "bad_codec" || code == "not_10bit" -> "Encoded stream format check failed ($clean)"
        code.startsWith("audio_") -> "Audio stream mismatch vs original ($clean)"
        code == "original_missing" -> "Original video no longer exists on phone"
        code == "size_changed_before_pull" -> "Video size changed while preparing transfer"
        code == "pull_size_mismatch" || code == "pull_sha256_mismatch" -> "USB pull integrity check mismatch"
        code == "row_readback_failed" -> "MediaStore row check failed after swap"
        code == "post_swap_sha256_mismatch" -> "Phone file checksum mismatch after swap"
        code == "swap_failed_restored" -> "Swap failed · original restored from PC archive"
        code == "swap_failed_restore_failed" -> "Swap failed and auto-restore failed · run `slimmer restore` on PC ($detail)"
        code == "archive_copy_failed" || code.startsWith("archive_") -> "PC archive copy failed its check · original left untouched ($clean)"
        code == "media_id_changed" || code == "date_taken_changed" -> "Gallery metadata changed during swap ($clean)"
        code == "unexpected_tracks" -> "Skipped: extra subtitle or metadata tracks"
        code == "unsupported_codec" -> "Skipped: unsupported codec ($detail)"
        code == "resolution_too_small" -> "Skipped: resolution below 320px ($detail)"
        code == "deep_fps_out_of_range" -> "Skipped: frame rate out of range ($detail fps)"
        code == "samsung_special" -> "Skipped: Samsung Slow-Mo / Hyperlapse video"
        code == "ffprobe_failed" -> "Skipped: could not inspect video streams"
        else -> clean
    }
}

@Composable
private fun TriageActionPill(
    label: String,
    accent: Color,
    enabled: Boolean = true,
    filled: Boolean = false,
    onClick: () -> Unit
) {
    val bg = when {
        !enabled -> accent.copy(alpha = 0.08f)
        filled -> accent.copy(alpha = 0.22f)
        else -> PillSurface
    }
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(10.dp))
            .background(bg)
            .border(1.dp, accent.copy(alpha = if (enabled) 0.5f else 0.25f), RoundedCornerShape(10.dp))
            .then(if (enabled) Modifier.clickable(onClick = onClick) else Modifier)
            .padding(horizontal = 10.dp, vertical = 6.dp),
        contentAlignment = Alignment.Center
    ) {
        Text(
            text = label,
            color = if (enabled) accent else accent.copy(alpha = 0.7f),
            fontSize = 11.sp,
            fontWeight = FontWeight.Bold
        )
    }
}

@Composable
private fun TriageSummaryCard(
    st: SlimmerStatus,
    onOpenTriage: (TriageFilter) -> Unit
) {
    val reviewCnt = triageCountForState(st, "NEEDS_REVIEW")
    val failedCnt = triageCountForState(st, "FAILED")
    val keptCnt = triageCountForState(st, "KEEP_ORIGINAL")
    val skippedCnt = triageCountForState(st, "SKIPPED")
    val totalCnt = maxOf(reviewCnt + failedCnt + keptCnt + skippedCnt, st.triage.size)

    val cardAccent = when {
        reviewCnt + failedCnt > 0 -> ErrorRed
        keptCnt > 0 -> WarnAmber
        else -> GoldMain
    }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(18.dp))
            .background(CardSurface)
            .border(1.dp, cardAccent.copy(alpha = 0.45f), RoundedCornerShape(18.dp))
            .clickable { onOpenTriage(TriageFilter.ALL) }
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = "NEEDS ATTENTION & TRIAGE",
                    color = cardAccent,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.Bold,
                    letterSpacing = 1.2.sp
                )
                Text(
                    text = "$totalCnt video" + (if (totalCnt == 1) "" else "s") + " ready to review or retry",
                    color = TextCream,
                    fontSize = 15.sp,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.padding(top = 2.dp)
                )
            }
            TriageActionPill(
                label = "Open →",
                accent = cardAccent,
                filled = true,
                onClick = { onOpenTriage(TriageFilter.ALL) }
            )
        }

        Row(
            modifier = Modifier
                .fillMaxWidth()
                .horizontalScroll(rememberScrollState()),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            if (reviewCnt > 0) {
                TriageActionPill(
                    label = "Review · $reviewCnt",
                    accent = WarnAmber,
                    onClick = { onOpenTriage(TriageFilter.NEEDS_REVIEW) }
                )
            }
            if (failedCnt > 0) {
                TriageActionPill(
                    label = "Failed · $failedCnt",
                    accent = ErrorRed,
                    onClick = { onOpenTriage(TriageFilter.FAILED) }
                )
            }
            if (keptCnt > 0) {
                TriageActionPill(
                    label = "Kept Orig · $keptCnt",
                    accent = GoldLight,
                    onClick = { onOpenTriage(TriageFilter.KEEP_ORIGINAL) }
                )
            }
            if (skippedCnt > 0) {
                TriageActionPill(
                    label = "Skipped · $skippedCnt",
                    accent = TextMuted,
                    onClick = { onOpenTriage(TriageFilter.SKIPPED) }
                )
            }
        }
    }
}

@Composable
private fun SlimmerTriageScreen(
    st: SlimmerStatus,
    goldBrush: Brush,
    activeFilter: TriageFilter,
    onSelectFilter: (TriageFilter) -> Unit,
    onBack: () -> Unit
) {
    val context = LocalContext.current
    val countsByFilter = mapOf(
        TriageFilter.NEEDS_REVIEW to triageCountForState(st, "NEEDS_REVIEW"),
        TriageFilter.FAILED to triageCountForState(st, "FAILED"),
        TriageFilter.KEEP_ORIGINAL to triageCountForState(st, "KEEP_ORIGINAL"),
        TriageFilter.SKIPPED to triageCountForState(st, "SKIPPED")
    )
    val totalCount = maxOf(countsByFilter.values.sum(), st.triage.size)

    val filtered = remember(st.triage, activeFilter) {
        if (activeFilter.stateKey == null) {
            st.triage
        } else {
            st.triage.filter { it.state == activeFilter.stateKey }
        }
    }

    val bulkTargetState = activeFilter.stateKey ?: "ALL"
    val bulkPending = bulkTargetState in st.pendingDismissStates || "ALL" in st.pendingDismissStates
    var confirmBulkDismiss by remember(activeFilter) { mutableStateOf(false) }
    var compareItem by remember { mutableStateOf<SlimmerTriageItem?>(null) }
    var waitingPreviewJobId by remember { mutableStateOf<Long?>(null) }
    var previewPollTick by remember { mutableStateOf(0L) }

    LaunchedEffect(waitingPreviewJobId) {
        val targetId = waitingPreviewJobId ?: return@LaunchedEffect
        val deadline = System.currentTimeMillis() + 60_000L
        while (isActive && System.currentTimeMillis() < deadline) {
            if (SlimmerState.hasLocalPreview(targetId)) {
                val match = SlimmerState.status.value.triage.firstOrNull { it.id == targetId }
                if (match != null) {
                    compareItem = match
                }
                waitingPreviewJobId = null
                previewPollTick++
                break
            }
            previewPollTick++
            delay(600)
        }
        if (waitingPreviewJobId == targetId) {
            waitingPreviewJobId = null
        }
    }

    LaunchedEffect(confirmBulkDismiss) {
        if (confirmBulkDismiss) {
            delay(4500)
            confirmBulkDismiss = false
        }
    }

    val activeCompare = compareItem
    if (activeCompare != null) {
        TriageCompareScreen(
            item = activeCompare,
            goldBrush = goldBrush,
            onAction = { action ->
                SlimmerState.requestTriage(context, activeCompare.id, action)
            },
            onBack = {
                compareItem = null
                previewPollTick++
            }
        )
        return
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(BgObsidian)
            .statusBarsPadding()
            .navigationBarsPadding()
    ) {
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(220.dp)
        ) {
            drawCircle(
                brush = Brush.radialGradient(
                    colors = listOf(GoldDark.copy(alpha = 0.16f), Color.Transparent),
                    center = Offset(size.width * 0.5f, 0f),
                    radius = size.width * 0.85f
                ),
                radius = size.width * 0.85f,
                center = Offset(size.width * 0.5f, 0f)
            )
        }

        Column(modifier = Modifier.fillMaxSize()) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 20.dp, vertical = 14.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text(
                        text = "TRIAGE & REVIEW",
                        style = TextStyle(
                            brush = goldBrush,
                            fontSize = 20.sp,
                            fontWeight = FontWeight.ExtraBold,
                            letterSpacing = 2.sp
                        )
                    )
                    Text(
                        text = "$totalCount item" + (if (totalCount == 1) "" else "s") + " needing decision or retry",
                        color = TextMuted,
                        fontSize = 12.sp,
                        modifier = Modifier.padding(top = 4.dp)
                    )
                }

                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(50))
                        .background(PillSurface)
                        .border(1.dp, GoldDark.copy(alpha = 0.4f), RoundedCornerShape(50))
                        .clickable(onClick = onBack)
                        .padding(horizontal = 14.dp, vertical = 8.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text(
                        text = "← Back",
                        color = GoldLight,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.SemiBold
                    )
                }
            }

            // Filter chips row
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState())
                    .padding(horizontal = 16.dp, vertical = 4.dp),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                TriageFilter.entries.forEach { filter ->
                    val cnt = if (filter.stateKey == null) totalCount else (countsByFilter[filter] ?: 0)
                    val selected = filter == activeFilter
                    val accent = when (filter) {
                        TriageFilter.ALL -> GoldMain
                        TriageFilter.NEEDS_REVIEW -> WarnAmber
                        TriageFilter.FAILED -> ErrorRed
                        TriageFilter.KEEP_ORIGINAL -> GoldLight
                        TriageFilter.SKIPPED -> TextMuted
                    }
                    TriageActionPill(
                        label = "${filter.label} ($cnt)",
                        accent = if (selected) accent else TextMuted,
                        filled = selected,
                        onClick = { onSelectFilter(filter) }
                    )
                }
            }

            if (filtered.isNotEmpty()) {
                val expectedCatCount = if (activeFilter.stateKey == null) totalCount else (countsByFilter[activeFilter] ?: filtered.size)
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 18.dp, vertical = 6.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Text(
                        text = if (filtered.size < expectedCatCount) {
                            "Showing latest ${filtered.size} of $expectedCatCount"
                        } else {
                            "${filtered.size} shown"
                        },
                        color = TextDim,
                        fontSize = 11.sp
                    )
                    when {
                        bulkPending -> {
                            TriageActionPill(
                                label = "QUEUED: Dismiss All…",
                                accent = WarnAmber,
                                enabled = false,
                                onClick = {}
                            )
                        }
                        confirmBulkDismiss -> {
                            TriageActionPill(
                                label = "Tap again to dismiss all (${expectedCatCount})",
                                accent = ErrorRed,
                                filled = true,
                                onClick = {
                                    confirmBulkDismiss = false
                                    SlimmerState.requestDismissState(context, bulkTargetState)
                                }
                            )
                        }
                        else -> {
                            TriageActionPill(
                                label = if (activeFilter == TriageFilter.ALL) "Dismiss All ($expectedCatCount)" else "Dismiss ${activeFilter.label} ($expectedCatCount)",
                                accent = TextMuted,
                                onClick = { confirmBulkDismiss = true }
                            )
                        }
                    }
                }
            }

            LazyColumn(
                modifier = Modifier.fillMaxSize(),
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
                verticalArrangement = Arrangement.spacedBy(10.dp)
            ) {
                if (filtered.isEmpty()) {
                    item {
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(16.dp))
                                .background(CardSurface)
                                .border(1.dp, GoldDark.copy(alpha = 0.25f), RoundedCornerShape(16.dp))
                                .padding(24.dp),
                            contentAlignment = Alignment.Center
                        ) {
                            Text(
                                text = "Nothing to triage in ${activeFilter.label}",
                                color = SafeGreen,
                                fontSize = 14.sp,
                                fontWeight = FontWeight.SemiBold
                            )
                        }
                    }
                } else {
                    items(filtered, key = { it.id }) { item ->
                        val pendingAct = st.pendingTriageActions[item.id]
                            ?: if (bulkPending) "dismiss_state" else null
                        val hasLocalPreview = remember(item.id, st.lastReportWallMs, previewPollTick) {
                            SlimmerState.hasLocalPreview(item.id)
                        }
                        TriageJobCard(
                            item = item,
                            pendingAction = pendingAct,
                            hasLocalPreview = hasLocalPreview,
                            onCompare = {
                                if (hasLocalPreview) {
                                    compareItem = item
                                } else {
                                    waitingPreviewJobId = item.id
                                    SlimmerState.requestTriage(context, item.id, "preview")
                                }
                            },
                            onAction = { action ->
                                SlimmerState.requestTriage(context, item.id, action)
                            }
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun TriageJobCard(
    item: SlimmerTriageItem,
    pendingAction: String?,
    hasLocalPreview: Boolean,
    onCompare: () -> Unit,
    onAction: (String) -> Unit
) {
    var confirmForceAccept by remember(item.id, item.state, item.reason) { mutableStateOf(false) }

    LaunchedEffect(confirmForceAccept) {
        if (confirmForceAccept) {
            delay(4500)
            confirmForceAccept = false
        }
    }

    val (stateLabel, stateAccent) = when (item.state) {
        "NEEDS_REVIEW" -> "NEEDS REVIEW" to WarnAmber
        "FAILED" -> "FAILED" to ErrorRed
        "KEEP_ORIGINAL" -> "KEPT ORIGINAL" to GoldLight
        "SKIPPED" -> "SKIPPED" to TextMuted
        else -> item.state to TextMuted
    }

    val humanReason = formatTriageReason(item.reason)
    val tsFormatted = formatTimestamp(item.ts)
    val showSaving = item.after != null && item.after > 0L && item.before > 0L
    val savingPct = if (showSaving) {
        (((item.before - item.after!!).toDouble() / item.before.toDouble()) * 100.0).toInt()
    } else {
        null
    }

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(16.dp))
            .background(CardSurface)
            .border(
                1.dp,
                if (pendingAction != null) WarnAmber.copy(alpha = 0.55f) else stateAccent.copy(alpha = 0.38f),
                RoundedCornerShape(16.dp)
            )
            .padding(horizontal = 15.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        // Header row: Badge + Filename + Timestamp
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
                modifier = Modifier.weight(1f)
            ) {
                Box(
                    modifier = Modifier
                        .clip(RoundedCornerShape(6.dp))
                        .background(stateAccent.copy(alpha = 0.14f))
                        .border(1.dp, stateAccent.copy(alpha = 0.45f), RoundedCornerShape(6.dp))
                        .padding(horizontal = 7.dp, vertical = 2.dp)
                ) {
                    Text(
                        text = stateLabel,
                        color = stateAccent,
                        fontSize = 10.sp,
                        fontWeight = FontWeight.ExtraBold
                    )
                }
                Text(
                    text = item.name,
                    color = TextCream,
                    fontSize = 14.sp,
                    fontWeight = FontWeight.Bold,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
            }
            if (tsFormatted.isNotEmpty()) {
                Spacer(modifier = Modifier.width(6.dp))
                Text(
                    text = tsFormatted,
                    color = TextDim,
                    fontSize = 10.sp
                )
            }
        }

        // Reason
        Text(
            text = humanReason,
            color = if (item.state == "FAILED") ErrorRed else TextCream.copy(alpha = 0.9f),
            fontSize = 12.sp,
            fontWeight = FontWeight.Medium
        )
        if (item.reason.isNotBlank() && item.reason != humanReason) {
            Text(
                text = item.reason,
                color = TextDim,
                fontSize = 11.sp,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis
            )
        }

        // Metrics row
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .horizontalScroll(rememberScrollState()),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            val sizeText = if (showSaving) {
                "${formatSizeSmart(item.before)} → ${formatSizeSmart(item.after!!)} (${if (savingPct!! >= 0) "-$savingPct%" else "+${-savingPct}%"})"
            } else {
                "Orig ${formatSizeSmart(item.before)}"
            }
            Text(text = sizeText, color = TextMuted, fontSize = 11.sp, fontWeight = FontWeight.SemiBold)
            if (item.hdr.isNotBlank() && item.hdr != "sdr") {
                Text(text = item.hdr.uppercase(Locale.US), color = GoldMain, fontSize = 11.sp, fontWeight = FontWeight.Bold)
            }
            if (item.cq != null) {
                Text(text = "CQ ${item.cq}", color = GoldLight, fontSize = 11.sp, fontWeight = FontWeight.SemiBold)
            }
            if (item.vmaf != null) {
                Text(
                    text = String.format(Locale.US, "VMAF %.1f", item.vmaf),
                    color = WarnAmber,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.SemiBold
                )
            }
            if (item.attempts > 0) {
                Text(text = "Tries ${item.attempts}", color = TextDim, fontSize = 11.sp)
            }
        }

        // Controls row
        if (pendingAction != null) {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(10.dp))
                    .background(WarnAmber.copy(alpha = 0.1f))
                    .border(1.dp, WarnAmber.copy(alpha = 0.45f), RoundedCornerShape(10.dp))
                    .padding(horizontal = 12.dp, vertical = 8.dp),
                contentAlignment = Alignment.Center
            ) {
                Text(
                    text = "QUEUED: ${triageActionLabel(pendingAction).uppercase(Locale.US)} · waiting for PC",
                    color = WarnAmber,
                    fontSize = 11.sp,
                    fontWeight = FontWeight.ExtraBold
                )
            }
        } else {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    if (hasLocalPreview || item.canPreview) {
                        TriageActionPill(
                            label = if (hasLocalPreview) "👁 Compare" else "👁 Preview",
                            accent = if (hasLocalPreview) SafeGreen else GoldMain,
                            filled = true,
                            onClick = onCompare
                        )
                    }
                    TriageActionPill(
                        label = "↺ Retry",
                        accent = SafeGreen,
                        filled = !hasLocalPreview,
                        onClick = { onAction("retry") }
                    )
                    if (item.canRetryLowerCq) {
                        val nextLow = maxOf(10, (item.cq ?: 24) - 4)
                        TriageActionPill(
                            label = "Retry CQ $nextLow",
                            accent = GoldMain,
                            filled = true,
                            onClick = { onAction("retry_lower_cq") }
                        )
                    }
                    if (item.canRetryHigherCq) {
                        val nextHigh = minOf(52, (item.cq ?: 24) + 4)
                        TriageActionPill(
                            label = "Retry CQ $nextHigh",
                            accent = GoldLight,
                            filled = true,
                            onClick = { onAction("retry_higher_cq") }
                        )
                    }
                    TriageActionPill(
                        label = "Dismiss",
                        accent = TextMuted,
                        onClick = { onAction("dismiss") }
                    )
                }

                if (item.canForceAccept) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(RoundedCornerShape(10.dp))
                            .background(
                                if (confirmForceAccept) ErrorRed.copy(alpha = 0.22f) else WarnAmber.copy(alpha = 0.1f)
                            )
                            .border(
                                1.dp,
                                if (confirmForceAccept) ErrorRed else WarnAmber.copy(alpha = 0.45f),
                                RoundedCornerShape(10.dp)
                            )
                            .clickable {
                                if (confirmForceAccept) {
                                    confirmForceAccept = false
                                    onAction("force_accept")
                                } else {
                                    confirmForceAccept = true
                                }
                            }
                            .padding(horizontal = 12.dp, vertical = 8.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text(
                            text = if (confirmForceAccept) {
                                "Tap again to confirm: verify integrity & push anyway"
                            } else {
                                "✓ Accept Anyway (bypass VMAF/size gate)"
                            },
                            color = if (confirmForceAccept) ErrorRed else WarnAmber,
                            fontSize = 11.sp,
                            fontWeight = FontWeight.Bold
                        )
                    }
                }
            }
        }
    }
}
