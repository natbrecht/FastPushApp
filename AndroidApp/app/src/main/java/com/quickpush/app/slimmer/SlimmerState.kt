package com.quickpush.app.slimmer

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.core.app.NotificationCompat
import com.quickpush.app.MainActivity
import kotlinx.coroutines.flow.MutableStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.util.Locale

data class SlimmerActiveJob(
    val slot: String,
    val name: String,
    val stage: String,
    val pct: Int,
    val detail: String = ""
)

data class SlimmerRecentItem(
    val id: Long = 0L,
    val name: String,
    val before: Long,
    val after: Long,
    val state: String = "DONE",
    val ts: Long
)

data class SlimmerErrorItem(
    val id: Long = 0L,
    val name: String,
    val state: String = "",
    val msg: String
)

data class SlimmerTriageItem(
    val id: Long,
    val name: String,
    val state: String,
    val reason: String,
    val before: Long,
    val after: Long?,
    val hdr: String,
    val cq: Int?,
    val vmaf: Double?,
    val attempts: Int,
    val ts: Long,
    val canForceAccept: Boolean,
    val canRetryLowerCq: Boolean,
    val canRetryHigherCq: Boolean,
    val canPreview: Boolean = false
)

data class SlimmerTriageAction(
    val reqId: String,
    val jobId: Long,
    val action: String,
    val targetState: String? = null,
    val requestedAt: Long = System.currentTimeMillis()
)

data class SlimmerStatus(
    val enabled: Boolean = true,
    val swapInProgress: Boolean = false,
    val indexInProgress: Boolean = false,
    val session: String = "idle",
    val stage: String = "idle",
    val current: String = "",
    val currentPct: Int = 0,
    val currentDetail: String = "",
    val activeJobs: List<SlimmerActiveJob> = emptyList(),
    val pendingRevertIds: Set<Long> = emptySet(),
    val queueCount: Int = 0,
    val queueBytes: Long = 0L,
    val doneCount: Int = 0,
    val bytesBefore: Long = 0L,
    val bytesAfter: Long = 0L,
    val recent: List<SlimmerRecentItem> = emptyList(),
    val errors: List<SlimmerErrorItem> = emptyList(),
    val triageCounts: Map<String, Int> = emptyMap(),
    val triage: List<SlimmerTriageItem> = emptyList(),
    val pendingTriageActions: Map<Long, String> = emptyMap(),
    val pendingDismissStates: Set<String> = emptySet(),
    val ts: Long = 0L,
    val lastReportWallMs: Long = 0L
)

object SlimmerState {
    private const val PREFS_NAME = "slimmer"
    private const val KEY_ENABLED = "enabled"
    private const val KEY_LAST_REPORT = "last_report_json"
    private const val KEY_PENDING_TRIAGE = "pending_triage_actions_json"
    private const val NOTIF_CHANNEL_ID = "slimmer"
    private const val NOTIF_ID = 7301
    private const val PREVIEWS_ROOT = "/storage/emulated/0/.quickpush_slimmer/previews"

    fun previewDirForJob(jobId: Long): java.io.File = java.io.File("$PREVIEWS_ROOT/$jobId")

    fun hasLocalPreview(jobId: Long): Boolean {
        if (jobId <= 0L) return false
        val dir = previewDirForJob(jobId)
        return java.io.File(dir, "meta.json").isFile
    }

    val status = MutableStateFlow(SlimmerStatus())
    private val pendingReverts = LinkedHashSet<Long>()
    private val pendingTriage = ArrayList<SlimmerTriageAction>()
    private var reqSeq = 0L

    @Volatile
    private var initialized = false

    @Synchronized
    fun ensureInit(context: Context) {
        if (initialized) return
        initialized = true
        val sp = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val enabled = sp.getBoolean(KEY_ENABLED, true)
        loadPendingTriage(sp)
        val rawJson = sp.getString(KEY_LAST_REPORT, null)
        var parsed = SlimmerStatus(
            enabled = enabled,
            pendingTriageActions = pendingJobMap(),
            pendingDismissStates = pendingStateSet()
        )
        if (!rawJson.isNullOrBlank()) {
            try {
                parsed = parseReportJson(
                    jsonStr = rawJson,
                    enabled = enabled,
                    wallMs = 0L,
                    swapInProgress = false,
                    indexInProgress = false,
                    currentPendingReverts = emptySet(),
                    currentPendingTriage = pendingJobMap(),
                    currentPendingDismissStates = pendingStateSet()
                )
            } catch (_: Throwable) {
            }
        }
        status.value = parsed
    }

    private fun pendingJobMap(): Map<Long, String> {
        val map = LinkedHashMap<Long, String>()
        for (a in pendingTriage) {
            if (a.jobId > 0L) map[a.jobId] = a.action
        }
        return map
    }

    private fun pendingStateSet(): Set<String> {
        val set = LinkedHashSet<String>()
        for (a in pendingTriage) {
            if (a.action == "dismiss_state" && !a.targetState.isNullOrBlank()) {
                set.add(a.targetState)
            }
        }
        return set
    }

    private fun loadPendingTriage(sp: android.content.SharedPreferences) {
        pendingTriage.clear()
        val raw = sp.getString(KEY_PENDING_TRIAGE, null) ?: return
        try {
            val arr = JSONArray(raw)
            for (i in 0 until arr.length()) {
                val obj = arr.optJSONObject(i) ?: continue
                val reqId = obj.optString("reqId", "")
                val action = obj.optString("action", "")
                if (reqId.isBlank() || action.isBlank()) continue
                val tgt = if (obj.isNull("targetState")) null else obj.optString("targetState", "")
                pendingTriage += SlimmerTriageAction(
                    reqId = reqId,
                    jobId = obj.optLong("jobId", 0L),
                    action = action,
                    targetState = tgt?.takeIf { it.isNotBlank() },
                    requestedAt = obj.optLong("requestedAt", 0L)
                )
            }
        } catch (_: Throwable) {
        }
    }

    private fun persistPendingTriage(appCtx: Context) {
        val arr = JSONArray()
        for (a in pendingTriage) {
            val o = JSONObject()
                .put("reqId", a.reqId)
                .put("jobId", a.jobId)
                .put("action", a.action)
                .put("requestedAt", a.requestedAt)
            if (!a.targetState.isNullOrBlank()) {
                o.put("targetState", a.targetState)
            }
            arr.put(o)
        }
        appCtx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_PENDING_TRIAGE, arr.toString())
            .apply()
    }

    @Synchronized
    fun requestTriage(context: Context, jobId: Long, action: String) {
        if (jobId <= 0L || action.isBlank()) return
        ensureInit(context)
        val appCtx = context.applicationContext
        val now = System.currentTimeMillis()
        reqSeq += 1L
        val reqId = "$jobId:$action:$now:$reqSeq"
        pendingTriage.removeAll { it.jobId == jobId }
        pendingTriage += SlimmerTriageAction(
            reqId = reqId,
            jobId = jobId,
            action = action,
            requestedAt = now
        )
        persistPendingTriage(appCtx)
        status.value = status.value.copy(
            pendingTriageActions = pendingJobMap(),
            pendingDismissStates = pendingStateSet()
        )
    }

    @Synchronized
    fun requestDismissState(context: Context, targetState: String) {
        if (targetState.isBlank()) return
        ensureInit(context)
        val appCtx = context.applicationContext
        val now = System.currentTimeMillis()
        reqSeq += 1L
        val reqId = "state:$targetState:dismiss_state:$now:$reqSeq"
        pendingTriage.removeAll { it.action == "dismiss_state" && it.targetState == targetState }
        pendingTriage += SlimmerTriageAction(
            reqId = reqId,
            jobId = 0L,
            action = "dismiss_state",
            targetState = targetState,
            requestedAt = now
        )
        persistPendingTriage(appCtx)
        status.value = status.value.copy(
            pendingTriageActions = pendingJobMap(),
            pendingDismissStates = pendingStateSet()
        )
    }

    @Synchronized
    fun getPendingTriageActions(context: Context): JSONArray {
        ensureInit(context)
        val arr = JSONArray()
        for (a in pendingTriage) {
            val o = JSONObject()
                .put("reqId", a.reqId)
                .put("jobId", a.jobId)
                .put("action", a.action)
                .put("requestedAt", a.requestedAt)
            if (!a.targetState.isNullOrBlank()) {
                o.put("targetState", a.targetState)
            }
            arr.put(o)
        }
        return arr
    }

    @Synchronized
    fun requestRevert(context: Context, jobId: Long) {
        if (jobId <= 0L) return
        ensureInit(context)
        pendingReverts.add(jobId)
        val prev = status.value
        status.value = prev.copy(pendingRevertIds = pendingReverts.toSet())
    }

    @Synchronized
    fun getPendingReverts(context: Context): List<Long> {
        ensureInit(context)
        return pendingReverts.toList()
    }

    @Synchronized
    fun isEnabled(context: Context): Boolean {
        ensureInit(context)
        return status.value.enabled
    }

    @Synchronized
    fun setEnabled(context: Context, enabled: Boolean) {
        ensureInit(context)
        val appCtx = context.applicationContext
        appCtx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putBoolean(KEY_ENABLED, enabled)
            .apply()
        val prev = status.value
        val next = prev.copy(enabled = enabled)
        status.value = next
        updateNotification(appCtx, prev, next)
    }

    @Synchronized
    fun setSwapInProgress(context: Context, inProgress: Boolean) {
        ensureInit(context)
        val prev = status.value
        val next = prev.copy(swapInProgress = inProgress)
        status.value = next
    }

    @Synchronized
    fun setIndexInProgress(context: Context, inProgress: Boolean) {
        ensureInit(context)
        val prev = status.value
        val next = prev.copy(indexInProgress = inProgress)
        status.value = next
    }

    @Synchronized
    fun onPing(context: Context) {
        ensureInit(context)
        val prev = status.value
        status.value = prev.copy(lastReportWallMs = System.currentTimeMillis())
    }

    @Synchronized
    fun onReport(context: Context, jsonStr: String) {
        ensureInit(context)
        val appCtx = context.applicationContext
        val prev = status.value
        val nowMs = System.currentTimeMillis()
        val obj = JSONObject(jsonStr)
        val ackArr = obj.optJSONArray("triageAck")
        if (ackArr != null && ackArr.length() > 0) {
            val acked = HashSet<String>()
            for (i in 0 until ackArr.length()) {
                val r = ackArr.optString(i, "")
                if (r.isNotBlank()) acked.add(r)
            }
            if (acked.isNotEmpty() && pendingTriage.removeAll { it.reqId in acked }) {
                persistPendingTriage(appCtx)
            }
        }
        val next = parseReportJson(
            jsonStr = jsonStr,
            enabled = prev.enabled,
            wallMs = nowMs,
            swapInProgress = prev.swapInProgress,
            indexInProgress = prev.indexInProgress,
            currentPendingReverts = pendingReverts.toSet(),
            currentPendingTriage = pendingJobMap(),
            currentPendingDismissStates = pendingStateSet()
        )
        // Clear any pending revert IDs that are now RESTORED or no longer in DONE state
        val stillDoneIds = next.recent.filter { it.state != "RESTORED" }.map { it.id }.toSet()
        pendingReverts.retainAll(stillDoneIds)
        val finalNext = next.copy(pendingRevertIds = pendingReverts.toSet())

        appCtx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_LAST_REPORT, jsonStr)
            .apply()
        status.value = finalNext
        updateNotification(appCtx, prev, finalNext)
    }

    private fun parseReportJson(
        jsonStr: String,
        enabled: Boolean,
        wallMs: Long,
        swapInProgress: Boolean,
        indexInProgress: Boolean,
        currentPendingReverts: Set<Long>,
        currentPendingTriage: Map<Long, String>,
        currentPendingDismissStates: Set<String>
    ): SlimmerStatus {
        val obj = JSONObject(jsonStr)
        val recentList = ArrayList<SlimmerRecentItem>()
        val recentArr = obj.optJSONArray("recent")
        if (recentArr != null) {
            for (i in 0 until recentArr.length()) {
                val item = recentArr.optJSONObject(i) ?: continue
                recentList += SlimmerRecentItem(
                    id = item.optLong("id", 0L),
                    name = item.optString("name", ""),
                    before = item.optLong("before", 0L),
                    after = item.optLong("after", 0L),
                    state = item.optString("state", "DONE"),
                    ts = item.optLong("ts", 0L)
                )
            }
        }
        val errList = ArrayList<SlimmerErrorItem>()
        val errArr = obj.optJSONArray("errors")
        if (errArr != null) {
            for (i in 0 until errArr.length()) {
                val item = errArr.optJSONObject(i) ?: continue
                errList += SlimmerErrorItem(
                    id = item.optLong("id", 0L),
                    name = item.optString("name", ""),
                    state = if (item.isNull("state")) "" else item.optString("state", ""),
                    msg = item.optString("msg", "")
                )
            }
        }
        val triageCountMap = LinkedHashMap<String, Int>()
        val tcObj = obj.optJSONObject("triageCounts")
        if (tcObj != null) {
            val keys = tcObj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                triageCountMap[k] = tcObj.optInt(k, 0)
            }
        }
        val triageList = ArrayList<SlimmerTriageItem>()
        val triageArr = obj.optJSONArray("triage")
        if (triageArr != null) {
            for (i in 0 until triageArr.length()) {
                val item = triageArr.optJSONObject(i) ?: continue
                val id = item.optLong("id", 0L)
                if (id <= 0L) continue
                triageList += SlimmerTriageItem(
                    id = id,
                    name = item.optString("name", ""),
                    state = item.optString("state", ""),
                    reason = if (item.isNull("reason")) "" else item.optString("reason", ""),
                    before = item.optLong("before", 0L),
                    after = if (item.isNull("after")) null else item.optLong("after"),
                    hdr = if (item.isNull("hdr")) "" else item.optString("hdr", ""),
                    cq = if (item.isNull("cq")) null else item.optInt("cq"),
                    vmaf = if (item.isNull("vmaf")) null else item.optDouble("vmaf"),
                    attempts = item.optInt("attempts", 0),
                    ts = item.optLong("ts", 0L),
                    canForceAccept = item.optBoolean("canForceAccept", false),
                    canRetryLowerCq = item.optBoolean("canRetryLowerCq", false),
                    canRetryHigherCq = item.optBoolean("canRetryHigherCq", false),
                    canPreview = item.optBoolean("canPreview", false)
                )
            }
        }
        val activeList = ArrayList<SlimmerActiveJob>()
        val activeArr = obj.optJSONArray("activeJobs")
        if (activeArr != null) {
            for (i in 0 until activeArr.length()) {
                val item = activeArr.optJSONObject(i) ?: continue
                val n = item.optString("name", "")
                val stg = item.optString("stage", "idle")
                if (n.isNotBlank() && stg != "idle") {
                    activeList += SlimmerActiveJob(
                        slot = item.optString("slot", "Worker-$i"),
                        name = n,
                        stage = stg,
                        pct = item.optInt("pct", 0),
                        detail = item.optString("detail", "")
                    )
                }
            }
        }
        val legacyStage = obj.optString("stage", "idle")
        val legacyCurrent = obj.optString("current", "")
        val legacyPct = obj.optInt("currentPct", 0)
        val legacyDetail = obj.optString("currentDetail", "")
        if (activeList.isEmpty() && legacyStage != "idle" && legacyCurrent.isNotBlank()) {
            activeList += SlimmerActiveJob(
                slot = "Encoder-1",
                name = legacyCurrent,
                stage = legacyStage,
                pct = legacyPct,
                detail = legacyDetail
            )
        }
        return SlimmerStatus(
            enabled = enabled,
            swapInProgress = swapInProgress,
            indexInProgress = indexInProgress,
            session = obj.optString("session", "idle"),
            stage = legacyStage,
            current = legacyCurrent,
            currentPct = legacyPct,
            currentDetail = legacyDetail,
            activeJobs = activeList,
            pendingRevertIds = currentPendingReverts,
            queueCount = obj.optInt("queueCount", 0),
            queueBytes = obj.optLong("queueBytes", 0L),
            doneCount = obj.optInt("doneCount", 0),
            bytesBefore = obj.optLong("bytesBefore", 0L),
            bytesAfter = obj.optLong("bytesAfter", 0L),
            recent = recentList,
            errors = errList,
            triageCounts = triageCountMap,
            triage = triageList,
            pendingTriageActions = currentPendingTriage,
            pendingDismissStates = currentPendingDismissStates,
            ts = obj.optLong("ts", 0L),
            lastReportWallMs = wallMs
        )
    }

    private fun ensureChannel(nm: NotificationManager) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(
                NOTIF_CHANNEL_ID,
                "Gallery Slimmer",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Background 4K60 AV1 video slimming progress"
                setShowBadge(false)
            }
            nm.createNotificationChannel(ch)
        }
    }

    private fun updateNotification(context: Context, prev: SlimmerStatus, next: SlimmerStatus) {
        try {
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
            ensureChannel(nm)

            val launchIntent = Intent(context, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
                putExtra("open_slimmer", true)
            }
            val pi = PendingIntent.getActivity(
                context,
                7301,
                launchIntent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )

            if (!next.enabled) {
                val usbBusy = next.swapInProgress ||
                    (System.currentTimeMillis() - next.lastReportWallMs < 10_000L &&
                        next.stage in setOf("pulling", "pushing", "swapping"))
                // Paused and idle: no notification (it used to be re-posted on every PC report).
                // Only warn while a USB step is still finishing, so you know not to unplug yet.
                if (!usbBusy) {
                    nm.cancel(NOTIF_ID)
                    return
                }
                val notif = NotificationCompat.Builder(context, NOTIF_CHANNEL_ID)
                    .setSmallIcon(android.R.drawable.stat_sys_warning)
                    .setContentTitle("Gallery Slimmer Paused")
                    .setContentText("Finishing current step (${next.stage}) — wait before unplugging…")
                    .setOngoing(false)
                    .setOnlyAlertOnce(true)
                    .setContentIntent(pi)
                    .build()
                nm.notify(NOTIF_ID, notif)
                return
            }

            if (next.session == "active") {
                val totalJobs = next.doneCount + next.queueCount
                val currentIdx = (next.doneCount + 1).coerceAtLeast(1)
                val shortName = next.current.removeSuffix(".mp4").removeSuffix(".MP4")
                val detailSuffix = if (next.currentDetail.isNotBlank()) " (${next.currentDetail})" else ""
                val stagePart = if (next.stage != "idle") {
                    "${next.stage}$detailSuffix ${next.currentPct}%"
                } else {
                    next.stage
                }
                val text = if (shortName.isNotEmpty() && totalJobs > 0) {
                    "Slimming $currentIdx/$totalJobs · $shortName · $stagePart"
                } else if (shortName.isNotEmpty()) {
                    "Slimming · $shortName · $stagePart"
                } else {
                    "Slimming · $stagePart"
                }

                val builder = NotificationCompat.Builder(context, NOTIF_CHANNEL_ID)
                    .setSmallIcon(android.R.drawable.stat_sys_upload)
                    .setContentTitle("Gallery Slimmer")
                    .setContentText(text)
                    .setOngoing(true)
                    .setOnlyAlertOnce(true)
                    .setContentIntent(pi)
                if (next.currentPct in 1..100) {
                    builder.setProgress(100, next.currentPct, false)
                }
                nm.notify(NOTIF_ID, builder.build())
            } else if (prev.session == "active" && next.session == "idle") {
                nm.cancel(NOTIF_ID)
                val savedBytes = (next.bytesBefore - next.bytesAfter).coerceAtLeast(0L)
                if (next.doneCount > 0 && savedBytes > 0L) {
                    val savedGb = savedBytes.toDouble() / (1024.0 * 1024.0 * 1024.0)
                    val summaryText = String.format(
                        Locale.US,
                        "Saved %.1f GB on %d video%s",
                        savedGb,
                        next.doneCount,
                        if (next.doneCount == 1) "" else "s"
                    )
                    val summary = NotificationCompat.Builder(context, NOTIF_CHANNEL_ID)
                        .setSmallIcon(android.R.drawable.stat_sys_download_done)
                        .setContentTitle("Gallery Slimmer")
                        .setContentText(summaryText)
                        .setOngoing(false)
                        .setAutoCancel(true)
                        .setContentIntent(pi)
                        .build()
                    nm.notify(NOTIF_ID, summary)
                }
            }
        } catch (_: Throwable) {
        }
    }
}
