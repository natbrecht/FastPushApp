package com.quickpush.app

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.provider.Settings
import org.json.JSONArray
import org.json.JSONObject
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver

enum class TelemetryPos(val id: String, val label: String) {
    TOP("top", "Top"),
    ABOVE_BAR("above_bar", "Above Bar"),
    BOTTOM("bottom", "Bottom");

    companion object {
        fun fromId(id: String): TelemetryPos = entries.firstOrNull { it.id == id } ?: ABOVE_BAR
    }
}

data class DevicePreset(
    val label: String,
    val ip: String,
    val isPc: Boolean = false
)

/** Wireless fallback, telemetry layout/metrics, and share settings. */
class Prefs(context: Context) {
    private val sp = context.applicationContext.getSharedPreferences("quickpush", Context.MODE_PRIVATE)

    var pcAddress: String
        get() = sp.getString("pc_address", "") ?: ""
        set(v) = sp.edit().putString("pc_address", v.trim()).apply()

    var pcTailscaleIp: String
        get() = sp.getString("pc_tailscale_ip", "") ?: ""
        set(v) = sp.edit().putString("pc_tailscale_ip", v.trim()).apply()

    var devicePresets: List<DevicePreset>
        get() {
            val raw = sp.getString("device_presets_json", "") ?: ""
            if (raw.isBlank()) return emptyList()
            return try {
                val arr = JSONArray(raw)
                buildList {
                    for (i in 0 until arr.length()) {
                        val obj = arr.optJSONObject(i) ?: continue
                        val label = obj.optString("label", "").trim()
                        val ip = obj.optString("ip", "").trim()
                        if (label.isNotEmpty() && ip.isNotEmpty()) {
                            add(DevicePreset(label = label, ip = ip, isPc = obj.optBoolean("is_pc", false)))
                        }
                    }
                }
            } catch (_: Exception) {
                emptyList()
            }
        }
        set(list) {
            val arr = JSONArray()
            list.forEach { preset ->
                if (preset.label.isNotBlank() && preset.ip.isNotBlank()) {
                    arr.put(
                        JSONObject()
                            .put("label", preset.label.trim())
                            .put("ip", preset.ip.trim())
                            .put("is_pc", preset.isPc)
                    )
                }
            }
            sp.edit().putString("device_presets_json", arr.toString()).apply()
        }

    fun isPcHost(host: String): Boolean {
        val h = host.trim()
        if (h.isEmpty()) return false
        if (pcTailscaleIp.isNotEmpty() && h == pcTailscaleIp) return true
        return devicePresets.any { it.isPc && it.ip == h }
    }

    fun exportBackupJson(): String {
        val presetsArr = JSONArray()
        devicePresets.forEach { p ->
            presetsArr.put(
                JSONObject()
                    .put("label", p.label)
                    .put("ip", p.ip)
                    .put("is_pc", p.isPc)
            )
        }
        return JSONObject()
            .put("pc_address", pcAddress)
            .put("pc_tailscale_ip", pcTailscaleIp)
            .put("token", token)
            .put("auto_install_code", autoInstallCode)
            .put("receive_folder", receiveFolder)
            .put("presets", presetsArr)
            .toString(2)
    }

    /**
     * Imports either an exported Android backup JSON or a Windows quickpush_config.json snippet.
     * Returns true if valid JSON was parsed and at least one setting was updated.
     */
    fun importBackupJson(rawJson: String): Boolean {
        val trimmed = rawJson.trim()
        if (trimmed.isEmpty()) return false
        return try {
            val obj = JSONObject(trimmed)
            var changed = false
            obj.optString("pc_address", "").trim().takeIf { it.isNotEmpty() }?.let {
                pcAddress = it; changed = true
            }
            obj.optString("pc_tailscale_ip", "").trim().takeIf { it.isNotEmpty() }?.let {
                pcTailscaleIp = it; changed = true
            }
            obj.optString("token", "").trim().takeIf { it.isNotEmpty() }?.let {
                token = it; changed = true
            }
            obj.optString("auto_install_code", "").trim().takeIf { it.isNotEmpty() }?.let {
                autoInstallCode = it; changed = true
            }
            obj.optString("receive_folder", "").trim().takeIf { it.isNotEmpty() }?.let {
                receiveFolder = it; changed = true
            }
            val presetsArr = obj.optJSONArray("presets")
            if (presetsArr != null) {
                val parsed = buildList {
                    for (i in 0 until presetsArr.length()) {
                        val p = presetsArr.optJSONObject(i) ?: continue
                        val label = p.optString("label", "").trim()
                        val ip = p.optString("ip", "").trim()
                        if (label.isNotEmpty() && ip.isNotEmpty()) {
                            add(DevicePreset(label, ip, p.optBoolean("is_pc", false)))
                        }
                    }
                }
                if (parsed.isNotEmpty()) {
                    devicePresets = parsed
                    changed = true
                }
            } else {
                val targets = obj.optJSONObject("targets")
                if (targets != null) {
                    val parsed = buildList {
                        val keys = targets.keys()
                        while (keys.hasNext()) {
                            val key = keys.next()
                            val t = targets.optJSONObject(key) ?: continue
                            val label = t.optString("label", key).trim()
                            val ip = t.optString("tailscale_ip", "").trim()
                            if (label.isNotEmpty() && ip.isNotEmpty()) {
                                add(DevicePreset(label, ip, isPc = false))
                            }
                        }
                    }
                    if (parsed.isNotEmpty()) {
                        devicePresets = parsed
                        changed = true
                    }
                }
            }
            changed
        } catch (_: Exception) {
            false
        }
    }

    var token: String
        get() = sp.getString("token", "") ?: ""
        set(v) = sp.edit().putString("token", v.trim()).apply()

    var telemetryPos: TelemetryPos
        get() = TelemetryPos.fromId(sp.getString("telemetry_pos", TelemetryPos.ABOVE_BAR.id) ?: TelemetryPos.ABOVE_BAR.id)
        set(v) = sp.edit().putString("telemetry_pos", v.id).apply()

    var showRoute: Boolean
        get() = sp.getBoolean("tel_route", true)
        set(v) = sp.edit().putBoolean("tel_route", v).apply()

    var showSpeed: Boolean
        get() = sp.getBoolean("tel_speed", true)
        set(v) = sp.edit().putBoolean("tel_speed", v).apply()

    var showEta: Boolean
        get() = sp.getBoolean("tel_eta", true)
        set(v) = sp.edit().putBoolean("tel_eta", v).apply()

    var showFile: Boolean
        get() = sp.getBoolean("tel_file", true)
        set(v) = sp.edit().putBoolean("tel_file", v).apply()

    var showBytes: Boolean
        get() = sp.getBoolean("tel_bytes", true)
        set(v) = sp.edit().putBoolean("tel_bytes", v).apply()

    var showElapsed: Boolean
        get() = sp.getBoolean("tel_elapsed", false)
        set(v) = sp.edit().putBoolean("tel_elapsed", v).apply()

    var openSharedLinks: Boolean
        get() = sp.getBoolean("open_shared_links", true)
        set(v) = sp.edit().putBoolean("open_shared_links", v).apply()

    var popUpOnReceive: Boolean
        get() = sp.getBoolean("pop_up_on_receive", true)
        set(v) = sp.edit().putBoolean("pop_up_on_receive", v).apply()

    var receiveFolder: String
        get() = (sp.getString("receive_folder", "Download/QuickPush") ?: "Download/QuickPush")
            .trim()
            .trim('/')
            .ifBlank { "Download/QuickPush" }
        set(v) = sp.edit().putString(
            "receive_folder",
            v.trim().replace('\\', '/').trim('/').ifBlank { "Download/QuickPush" }
        ).apply()

    var autoInstallCode: String
        get() = sp.getString("auto_install_code", "") ?: ""
        set(v) = sp.edit().putString("auto_install_code", v.trim()).apply()
}

private val ReceiveFolderPresets = listOf(
    "Download/QuickPush",
    "Download",
    "DCIM/QuickPush",
    "Pictures",
    "Movies"
)

@Composable
fun SettingsDialog(prefs: Prefs, onDismiss: () -> Unit) {
    var address by remember { mutableStateOf(prefs.pcAddress) }
    var token by remember { mutableStateOf(prefs.token) }
    var receiveFolder by remember { mutableStateOf(prefs.receiveFolder) }
    var presets by remember { mutableStateOf(prefs.devicePresets) }
    var showImportJson by remember { mutableStateOf(false) }
    var importJsonText by remember { mutableStateOf("") }
    var importStatus by remember { mutableStateOf<String?>(null) }
    var pos by remember { mutableStateOf(prefs.telemetryPos) }
    var showRoute by remember { mutableStateOf(prefs.showRoute) }
    var showSpeed by remember { mutableStateOf(prefs.showSpeed) }
    var showEta by remember { mutableStateOf(prefs.showEta) }
    var showFile by remember { mutableStateOf(prefs.showFile) }
    var showBytes by remember { mutableStateOf(prefs.showBytes) }
    var showElapsed by remember { mutableStateOf(prefs.showElapsed) }
    var openLinks by remember { mutableStateOf(prefs.openSharedLinks) }
    var popUpOnReceive by remember { mutableStateOf(prefs.popUpOnReceive) }
    var autoInstallCode by remember { mutableStateOf(prefs.autoInstallCode) }
    val context = LocalContext.current
    val lifecycleOwner = LocalLifecycleOwner.current
    var canOverlay by remember { mutableStateOf(Settings.canDrawOverlays(context)) }
    var canInstallApps by remember { mutableStateOf(ApkInstaller.canInstallPackages(context)) }
    DisposableEffect(lifecycleOwner) {
        val obs = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) {
                canOverlay = Settings.canDrawOverlays(context)
                canInstallApps = ApkInstaller.canInstallPackages(context)
            }
        }
        lifecycleOwner.lifecycle.addObserver(obs)
        onDispose { lifecycleOwner.lifecycle.removeObserver(obs) }
    }

    Dialog(onDismissRequest = onDismiss) {
        Column(
            modifier = Modifier
                .clip(RoundedCornerShape(20.dp))
                .background(Color(0xFF0C0A05))
                .border(1.dp, GoldDark.copy(alpha = 0.6f), RoundedCornerShape(20.dp))
                .padding(20.dp)
                .heightIn(max = 580.dp)
                .verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            Text("Tailscale Target Device", color = GoldMain, fontSize = 17.sp, fontWeight = FontWeight.Bold)
            Text(
                "Used when no USB cable is connected. Pick your PC, Phone, or Tablet on Tailscale.",
                color = Color(0xFFA69363), fontSize = 12.sp
            )
            SettingsField("Target Tailscale IP", address, "e.g. 100.64.0.10") { address = it }
            if (presets.isNotEmpty()) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    presets.forEach { preset ->
                        val active = address.trim() == preset.ip
                        Box(
                            modifier = Modifier
                                .clip(RoundedCornerShape(8.dp))
                                .background(if (active) Color(0xFF261E0A) else Color.Black)
                                .border(
                                    1.dp,
                                    if (active) GoldMain else GoldDark.copy(alpha = 0.35f),
                                    RoundedCornerShape(8.dp)
                                )
                                .clickable { address = preset.ip }
                                .padding(horizontal = 10.dp, vertical = 6.dp)
                        ) {
                            Text(
                                text = "${preset.label} · ${preset.ip}",
                                color = if (active) GoldLight else Color(0xFFA69363),
                                fontSize = 11.sp,
                                fontWeight = if (active) FontWeight.Bold else FontWeight.Medium
                            )
                        }
                    }
                }
            }
            SettingsField("Shared Secret (required for USB & Tailscale)", token, "token from quickpush_config.json") { token = it }

            Text(
                "Receiving Files",
                color = GoldMain,
                fontSize = 17.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(top = 6.dp)
            )
            Text(
                "Destination folder on this device (/storage/emulated/0/…)",
                color = Color(0xFFA69363),
                fontSize = 12.sp
            )
            SettingsField("Destination Folder", receiveFolder, "Download/QuickPush") { receiveFolder = it }
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp)
            ) {
                ReceiveFolderPresets.forEach { preset ->
                    val active = receiveFolder.trim().trim('/') == preset
                    Box(
                        modifier = Modifier
                            .clip(RoundedCornerShape(8.dp))
                            .background(if (active) Color(0xFF261E0A) else Color.Black)
                            .border(
                                1.dp,
                                if (active) GoldMain else GoldDark.copy(alpha = 0.35f),
                                RoundedCornerShape(8.dp)
                            )
                            .clickable { receiveFolder = preset }
                            .padding(horizontal = 10.dp, vertical = 6.dp)
                    ) {
                        Text(
                            text = preset,
                            color = if (active) GoldLight else Color(0xFFA69363),
                            fontSize = 11.sp,
                            fontWeight = if (active) FontWeight.Bold else FontWeight.Medium
                        )
                    }
                }
            }
            SettingsToggleRow("Pop up & open Received on file arrive", popUpOnReceive) { popUpOnReceive = it }
            if (popUpOnReceive) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(10.dp))
                        .background(if (canOverlay) Color(0xFF121006) else Color(0xFF241B06))
                        .border(
                            1.dp,
                            if (canOverlay) GoldDark.copy(alpha = 0.3f) else GoldMain.copy(alpha = 0.7f),
                            RoundedCornerShape(10.dp)
                        )
                        .clickable {
                            val intent = Intent(
                                Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                                Uri.parse("package:${context.packageName}")
                            )
                            try {
                                context.startActivity(intent)
                            } catch (_: Exception) {
                                context.startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION))
                            }
                        }
                        .padding(horizontal = 12.dp, vertical = 9.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Text(
                        text = if (canOverlay) "Appear on top (background pop-up)" else "Grant \"Appear on top\" for pop-up",
                        color = if (canOverlay) Color(0xFFA69363) else GoldLight,
                        fontSize = 12.sp,
                        modifier = Modifier.weight(1f)
                    )
                    Text(
                        text = if (canOverlay) "GRANTED" else "GRANT",
                        color = if (canOverlay) GoldDeep else GoldMain,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Bold,
                        modifier = Modifier.padding(start = 8.dp)
                    )
                }
            }

            Text(
                "Auto-Install APK",
                color = GoldMain,
                fontSize = 17.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(top = 6.dp)
            )
            Text(
                "Only APKs sent with this matching code auto-install. Apps previously installed by QuickPush update silently (0 taps); first-time installs pop up a 1-tap prompt.",
                color = Color(0xFFA69363),
                fontSize = 12.sp
            )
            SettingsField("Auto-install code", autoInstallCode, "Leave blank to disable") { autoInstallCode = it }
            if (autoInstallCode.isNotBlank()) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(10.dp))
                        .background(if (canInstallApps) Color(0xFF121006) else Color(0xFF241B06))
                        .border(
                            1.dp,
                            if (canInstallApps) GoldDark.copy(alpha = 0.3f) else GoldMain.copy(alpha = 0.7f),
                            RoundedCornerShape(10.dp)
                        )
                        .clickable {
                            val intent = Intent(
                                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                                Uri.parse("package:${context.packageName}")
                            )
                            try {
                                context.startActivity(intent)
                            } catch (_: Exception) {
                                context.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES))
                            }
                        }
                        .padding(horizontal = 12.dp, vertical = 9.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.SpaceBetween
                ) {
                    Text(
                        text = if (canInstallApps) "Install unknown apps" else "Grant \"Install unknown apps\"",
                        color = if (canInstallApps) Color(0xFFA69363) else GoldLight,
                        fontSize = 12.sp,
                        modifier = Modifier.weight(1f)
                    )
                    Text(
                        text = if (canInstallApps) "GRANTED" else "GRANT",
                        color = if (canInstallApps) GoldDeep else GoldMain,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Bold,
                        modifier = Modifier.padding(start = 8.dp)
                    )
                }
            }

            Text(
                "Sending Screen Telemetry",
                color = GoldMain,
                fontSize = 17.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(top = 6.dp)
            )
            Text("Placement on the sending screen", color = Color(0xFFA69363), fontSize = 12.sp)
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                TelemetryPos.entries.forEach { option ->
                    val selected = pos == option
                    Box(
                        modifier = Modifier
                            .weight(1f)
                            .clip(RoundedCornerShape(10.dp))
                            .background(if (selected) Color(0xFF261E0A) else Color.Black)
                            .border(
                                1.dp,
                                if (selected) GoldMain else GoldDark.copy(alpha = 0.35f),
                                RoundedCornerShape(10.dp)
                            )
                            .clickable { pos = option }
                            .padding(vertical = 10.dp, horizontal = 6.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text(
                            text = option.label,
                            color = if (selected) GoldLight else Color(0xFFA69363),
                            fontSize = 12.sp,
                            fontWeight = if (selected) FontWeight.Bold else FontWeight.Medium,
                            textAlign = TextAlign.Center
                        )
                    }
                }
            }

            Text("Displayed stats (toggle any combination)", color = Color(0xFFA69363), fontSize = 12.sp)
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                SettingsToggleRow("Active Route (USB / Tailscale)", showRoute) { showRoute = it }
                SettingsToggleRow("Live Speed (MB/s)", showSpeed) { showSpeed = it }
                SettingsToggleRow("Remaining Time (ETA)", showEta) { showEta = it }
                SettingsToggleRow("Current File & Counter", showFile) { showFile = it }
                SettingsToggleRow("Transferred / Total Size", showBytes) { showBytes = it }
                SettingsToggleRow("Elapsed Time", showElapsed) { showElapsed = it }
            }

            Text(
                "Shared Links & Text",
                color = GoldMain,
                fontSize = 17.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(top = 6.dp)
            )
            SettingsToggleRow("Auto-open shared URLs in browser", openLinks) { openLinks = it }

            Text(
                "Config Backup JSON",
                color = GoldMain,
                fontSize = 17.sp,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(top = 6.dp)
            )
            Text(
                "Import your personal android_quickpush_backup.json (or quickpush_config.json) to restore presets, token, and auto-install code.",
                color = Color(0xFFA69363),
                fontSize = 12.sp
            )
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.spacedBy(8.dp)
            ) {
                Box(
                    modifier = Modifier
                        .weight(1f)
                        .clip(RoundedCornerShape(10.dp))
                        .background(Color(0xFF1B1507))
                        .border(1.dp, GoldDark.copy(alpha = 0.55f), RoundedCornerShape(10.dp))
                        .clickable {
                            showImportJson = !showImportJson
                            importStatus = null
                        }
                        .padding(vertical = 9.dp, horizontal = 10.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text(
                        if (showImportJson) "Hide Import" else "Import JSON",
                        color = GoldLight,
                        fontSize = 12.sp,
                        fontWeight = FontWeight.Bold
                    )
                }
                Box(
                    modifier = Modifier
                        .weight(1f)
                        .clip(RoundedCornerShape(10.dp))
                        .background(Color.Black)
                        .border(1.dp, GoldDark.copy(alpha = 0.4f), RoundedCornerShape(10.dp))
                        .clickable {
                            prefs.pcAddress = address
                            prefs.token = token
                            prefs.receiveFolder = receiveFolder
                            prefs.autoInstallCode = autoInstallCode
                            val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                            cm.setPrimaryClip(ClipData.newPlainText("QuickPush Config", prefs.exportBackupJson()))
                            importStatus = "Copied backup JSON to clipboard"
                        }
                        .padding(vertical = 9.dp, horizontal = 10.dp),
                    contentAlignment = Alignment.Center
                ) {
                    Text(
                        "Copy Backup",
                        color = Color(0xFFA69363),
                        fontSize = 12.sp,
                        fontWeight = FontWeight.Bold
                    )
                }
            }
            if (showImportJson) {
                SettingsField("Paste Backup JSON", importJsonText, "{\"token\":\"...\",\"presets\":[...]}") {
                    importJsonText = it
                }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(8.dp)
                ) {
                    Box(
                        modifier = Modifier
                            .weight(1f)
                            .clip(RoundedCornerShape(8.dp))
                            .background(Color.Black)
                            .border(1.dp, GoldDark.copy(alpha = 0.4f), RoundedCornerShape(8.dp))
                            .clickable {
                                val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                                val clipText = cm.primaryClip?.getItemAt(0)?.coerceToText(context)?.toString().orEmpty()
                                if (clipText.isNotBlank()) importJsonText = clipText
                            }
                            .padding(vertical = 8.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text("Paste Clipboard", color = Color(0xFFA69363), fontSize = 11.sp, fontWeight = FontWeight.Bold)
                    }
                    Box(
                        modifier = Modifier
                            .weight(1f)
                            .clip(RoundedCornerShape(8.dp))
                            .background(Color(0xFF261E0A))
                            .border(1.dp, GoldMain, RoundedCornerShape(8.dp))
                            .clickable {
                                if (prefs.importBackupJson(importJsonText)) {
                                    address = prefs.pcAddress
                                    token = prefs.token
                                    receiveFolder = prefs.receiveFolder
                                    autoInstallCode = prefs.autoInstallCode
                                    presets = prefs.devicePresets
                                    importStatus = "Imported config (${presets.size} presets)"
                                    showImportJson = false
                                    importJsonText = ""
                                } else {
                                    importStatus = "Invalid JSON or no recognized fields"
                                }
                            }
                            .padding(vertical = 8.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text("Apply JSON", color = GoldLight, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                    }
                }
            }
            if (importStatus != null) {
                Text(importStatus!!, color = GoldLight, fontSize = 11.sp)
            }

            Row(
                modifier = Modifier.fillMaxWidth().padding(top = 4.dp),
                horizontalArrangement = Arrangement.End,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text(
                    "Cancel", color = Color(0xFFA69363), fontSize = 14.sp,
                    modifier = Modifier.clickable(onClick = onDismiss).padding(12.dp)
                )
                Text(
                    "Save", color = GoldMain, fontSize = 14.sp, fontWeight = FontWeight.Bold,
                    modifier = Modifier
                        .clickable {
                            prefs.pcAddress = address
                            prefs.token = token
                            prefs.receiveFolder = receiveFolder
                            prefs.telemetryPos = pos
                            prefs.showRoute = showRoute
                            prefs.showSpeed = showSpeed
                            prefs.showEta = showEta
                            prefs.showFile = showFile
                            prefs.showBytes = showBytes
                            prefs.showElapsed = showElapsed
                            prefs.openSharedLinks = openLinks
                            prefs.popUpOnReceive = popUpOnReceive
                            prefs.autoInstallCode = autoInstallCode
                            onDismiss()
                        }
                        .padding(12.dp)
                )
            }
        }
    }
}

@Composable
private fun SettingsToggleRow(label: String, checked: Boolean, onToggle: (Boolean) -> Unit) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(10.dp))
            .background(if (checked) Color(0xFF1B1507) else Color(0xFF060502))
            .border(
                1.dp,
                if (checked) GoldDeep.copy(alpha = 0.55f) else GoldDark.copy(alpha = 0.2f),
                RoundedCornerShape(10.dp)
            )
            .clickable { onToggle(!checked) }
            .padding(horizontal = 12.dp, vertical = 9.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Text(
            text = label,
            color = if (checked) Color(0xFFFFF9E6) else Color(0xFFA69363),
            fontSize = 13.sp,
            fontWeight = FontWeight.Normal,
            modifier = Modifier.weight(1f)
        )
        Text(
            text = if (checked) "ON" else "OFF",
            color = if (checked) GoldMain else Color(0xFF6B5D3B),
            fontSize = 12.sp,
            fontWeight = FontWeight.Bold,
            modifier = Modifier.padding(start = 8.dp)
        )
    }
}

@Composable
private fun SettingsField(label: String, value: String, hint: String, onChange: (String) -> Unit) {
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(label, color = Color(0xFFA69363), fontSize = 12.sp)
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .clip(RoundedCornerShape(12.dp))
                .background(Color.Black)
                .border(1.dp, GoldDeep.copy(alpha = 0.5f), RoundedCornerShape(12.dp))
                .padding(horizontal = 14.dp, vertical = 12.dp)
        ) {
            if (value.isEmpty()) Text(hint, color = Color(0xFF6B5D3B), fontSize = 14.sp)
            BasicTextField(
                value = value,
                onValueChange = onChange,
                singleLine = true,
                textStyle = TextStyle(color = Color(0xFFFFF9E6), fontSize = 14.sp),
                cursorBrush = SolidColor(GoldMain),
                modifier = Modifier.fillMaxWidth()
            )
        }
    }
}
