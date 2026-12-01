package com.quickpush.app

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.app.NotificationCompat
import java.io.File

/**
 * Installs APKs through Android's PackageInstaller session API.
 *
 * - On Android 12+ (API 31+), requests USER_ACTION_NOT_REQUIRED so updates to apps
 *   previously installed by QuickPush complete silently with zero taps.
 * - First-time installs (or updates to apps originally installed via another source like ADB)
 *   receive STATUS_PENDING_USER_ACTION and immediately pop up the system install sheet.
 */
object ApkInstaller {
    private const val CH_INSTALL = "apk_install"
    private const val ID_CONFIRM_BASE = 2000
    private const val ID_RESULT_BASE = 3000

    fun ensureChannel(context: Context) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            nm.createNotificationChannel(
                NotificationChannel(
                    CH_INSTALL,
                    "APK auto-install",
                    NotificationManager.IMPORTANCE_HIGH
                )
            )
        }
    }

    fun canInstallPackages(context: Context): Boolean =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            context.packageManager.canRequestPackageInstalls()
        } else {
            true
        }

    fun install(context: Context, apkFile: File): Boolean {
        val appCtx = context.applicationContext
        if (!apkFile.exists() || !apkFile.isFile) {
            notifyStatus(appCtx, "Install failed", "APK file not found: ${apkFile.name}", ok = false, notifId = ID_RESULT_BASE)
            return false
        }

        if (!canInstallPackages(appCtx)) {
            val permIntent = Intent(
                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                Uri.parse("package:${appCtx.packageName}")
            ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            try {
                appCtx.startActivity(permIntent)
            } catch (_: Throwable) {
            }
            notifyAction(
                appCtx,
                "Allow QuickPush to install APKs",
                "Tap to enable \"Install unknown apps\" for ${apkFile.name}",
                permIntent,
                notifId = ID_CONFIRM_BASE
            )
            return false
        }

        val pm = appCtx.packageManager
        val (pkgName, appLabel) = readApkInfo(pm, apkFile)

        return try {
            val installer = pm.packageInstaller
            val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
                if (!pkgName.isNullOrBlank()) {
                    setAppPackageName(pkgName)
                }
                setSize(apkFile.length())
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    setInstallReason(PackageManager.INSTALL_REASON_USER)
                }
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
                }
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    setPackageSource(PackageInstaller.PACKAGE_SOURCE_LOCAL_FILE)
                }
            }

            val sessionId = installer.createSession(params)
            var committed = false
            try {
                installer.openSession(sessionId).use { session ->
                    apkFile.inputStream().use { input ->
                        session.openWrite("base.apk", 0L, apkFile.length()).use { output ->
                            val buf = ByteArray(256 * 1024)
                            while (true) {
                                val n = input.read(buf)
                                if (n <= 0) break
                                output.write(buf, 0, n)
                            }
                            session.fsync(output)
                        }
                    }

                    val callbackIntent = Intent(appCtx, ApkInstallReceiver::class.java).apply {
                        action = ApkInstallReceiver.ACTION_INSTALL_RESULT
                        putExtra(ApkInstallReceiver.EXTRA_APK_NAME, apkFile.name)
                        putExtra(ApkInstallReceiver.EXTRA_APP_LABEL, appLabel)
                        putExtra(ApkInstallReceiver.EXTRA_SESSION_ID, sessionId)
                        if (!pkgName.isNullOrBlank()) {
                            putExtra(ApkInstallReceiver.EXTRA_TARGET_PACKAGE, pkgName)
                        }
                    }
                    val piFlags = PendingIntent.FLAG_UPDATE_CURRENT or
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) PendingIntent.FLAG_MUTABLE else 0
                    val statusPi = PendingIntent.getBroadcast(appCtx, sessionId, callbackIntent, piFlags)
                    session.commit(statusPi.intentSender)
                    committed = true
                }
            } finally {
                if (!committed) {
                    try {
                        installer.abandonSession(sessionId)
                    } catch (_: Throwable) {
                    }
                }
            }
            true
        } catch (t: Throwable) {
            notifyStatus(
                appCtx,
                "Install failed",
                "${apkFile.name}: ${t.message ?: t.javaClass.simpleName}",
                ok = false,
                notifId = ID_RESULT_BASE
            )
            false
        }
    }

    @Suppress("DEPRECATION")
    private fun readApkInfo(pm: PackageManager, apkFile: File): Pair<String?, String> {
        return try {
            val info = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                pm.getPackageArchiveInfo(apkFile.absolutePath, PackageManager.PackageInfoFlags.of(0))
            } else {
                pm.getPackageArchiveInfo(apkFile.absolutePath, 0)
            }
            val pkg = info?.packageName
            val label = info?.applicationInfo?.let { ai ->
                ai.sourceDir = apkFile.absolutePath
                ai.publicSourceDir = apkFile.absolutePath
                pm.getApplicationLabel(ai)?.toString()?.takeIf { it.isNotBlank() }
            } ?: apkFile.nameWithoutExtension
            pkg to label
        } catch (_: Throwable) {
            null to apkFile.nameWithoutExtension
        }
    }

    internal fun cancelConfirmNotification(context: Context, sessionId: Int) {
        try {
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            nm.cancel(ID_CONFIRM_BASE + (sessionId and 0x3FF))
        } catch (_: Throwable) {
        }
    }

    internal fun notifyConfirmNeeded(context: Context, label: String, confirmIntent: Intent, sessionId: Int) {
        notifyAction(
            context,
            "Tap to install $label",
            "Confirm installation to finish",
            confirmIntent,
            notifId = ID_CONFIRM_BASE + (sessionId and 0x3FF)
        )
    }

    internal fun notifyAction(context: Context, title: String, text: String, actionIntent: Intent, notifId: Int) {
        ensureChannel(context)
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val pi = PendingIntent.getActivity(
            context,
            notifId,
            actionIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val notif = NotificationCompat.Builder(context, CH_INSTALL)
            .setSmallIcon(android.R.drawable.stat_sys_download_done)
            .setContentTitle(title)
            .setContentText(text)
            .setColor(0xFFD4AF37.toInt())
            .setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setContentIntent(pi)
            .build()
        try {
            nm.notify(notifId, notif)
        } catch (_: SecurityException) {
        }
    }

    internal fun notifyStatus(
        context: Context,
        title: String,
        text: String,
        ok: Boolean,
        notifId: Int,
        launchPackage: String? = null
    ) {
        ensureChannel(context)
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val builder = NotificationCompat.Builder(context, CH_INSTALL)
            .setSmallIcon(if (ok) android.R.drawable.stat_sys_download_done else android.R.drawable.stat_notify_error)
            .setContentTitle(title)
            .setContentText(text)
            .setColor(0xFFD4AF37.toInt())
            .setAutoCancel(true)
            .setTimeoutAfter(15_000)

        if (ok && !launchPackage.isNullOrBlank()) {
            val launch = try {
                context.packageManager.getLaunchIntentForPackage(launchPackage)
            } catch (_: Throwable) {
                null
            }
            if (launch != null) {
                launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                val pi = PendingIntent.getActivity(
                    context,
                    notifId,
                    launch,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
                builder.setContentIntent(pi)
            }
        }
        try {
            nm.notify(notifId, builder.build())
        } catch (_: SecurityException) {
        }
    }
}

class ApkInstallReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_INSTALL_RESULT) return
        val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)
        val sessionId = intent.getIntExtra(
            PackageInstaller.EXTRA_SESSION_ID,
            intent.getIntExtra(EXTRA_SESSION_ID, 0)
        )
        val apkName = intent.getStringExtra(EXTRA_APK_NAME) ?: "APK"
        val label = intent.getStringExtra(EXTRA_APP_LABEL) ?: apkName
        val pkg = intent.getStringExtra(PackageInstaller.EXTRA_PACKAGE_NAME)
            ?: intent.getStringExtra(EXTRA_TARGET_PACKAGE)
        val rawMessage = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)

        when (status) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                val confirmIntent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
                } else {
                    @Suppress("DEPRECATION")
                    intent.getParcelableExtra(Intent.EXTRA_INTENT)
                }
                if (confirmIntent != null) {
                    confirmIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                    try {
                        context.startActivity(confirmIntent)
                    } catch (_: Throwable) {
                    }
                    // Also post a tap-to-confirm notification in case background launch was suppressed (e.g. screen locked)
                    ApkInstaller.notifyConfirmNeeded(context, label, confirmIntent, sessionId)
                }
            }

            PackageInstaller.STATUS_SUCCESS -> {
                ApkInstaller.cancelConfirmNotification(context, sessionId)
                ApkInstaller.notifyStatus(
                    context,
                    "Installed $label",
                    "Updated via QuickPush",
                    ok = true,
                    notifId = 3000 + (sessionId and 0x3FF),
                    launchPackage = pkg
                )
            }

            PackageInstaller.STATUS_FAILURE_ABORTED -> {
                ApkInstaller.cancelConfirmNotification(context, sessionId)
                ApkInstaller.notifyStatus(
                    context,
                    "Install cancelled",
                    label,
                    ok = false,
                    notifId = 3000 + (sessionId and 0x3FF)
                )
            }

            else -> {
                ApkInstaller.cancelConfirmNotification(context, sessionId)
                val reason = when (status) {
                    PackageInstaller.STATUS_FAILURE_CONFLICT -> "Conflicts with existing app (different signature?)"
                    PackageInstaller.STATUS_FAILURE_INCOMPATIBLE -> "Incompatible with this device"
                    PackageInstaller.STATUS_FAILURE_INVALID -> "Invalid APK file"
                    PackageInstaller.STATUS_FAILURE_STORAGE -> "Not enough storage space"
                    PackageInstaller.STATUS_FAILURE_BLOCKED -> "Installation blocked by system"
                    else -> rawMessage?.takeIf { it.isNotBlank() } ?: "Install error ($status)"
                }
                ApkInstaller.notifyStatus(
                    context,
                    "Install failed: $label",
                    reason,
                    ok = false,
                    notifId = 3000 + (sessionId and 0x3FF)
                )
            }
        }
    }

    companion object {
        const val ACTION_INSTALL_RESULT = "com.quickpush.app.ACTION_APK_INSTALL_RESULT"
        const val EXTRA_APK_NAME = "extra_apk_name"
        const val EXTRA_APP_LABEL = "extra_app_label"
        const val EXTRA_TARGET_PACKAGE = "extra_target_package"
        const val EXTRA_SESSION_ID = "extra_session_id"
    }
}

class PackageReplacedReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            TransferService.ensureReceiverStarted(context.applicationContext)
        }
    }
}
