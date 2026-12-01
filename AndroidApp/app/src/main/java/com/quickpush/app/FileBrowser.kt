package com.quickpush.app

import android.content.Context
import android.content.Intent
import android.graphics.BitmapFactory
import android.media.ThumbnailUtils
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.provider.Settings
import android.util.LruCache
import android.webkit.MimeTypeMap
import android.widget.Toast
import androidx.core.content.FileProvider
import androidx.activity.compose.BackHandler
import androidx.compose.animation.AnimatedContent
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.animation.expandVertically
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.shrinkVertically
import androidx.compose.animation.togetherWith
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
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
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.scale
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import com.quickpush.app.slimmer.SlimmerScreen
import java.io.File
import java.nio.file.Files
import java.nio.file.attribute.BasicFileAttributes
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.ConcurrentHashMap
import kotlin.math.PI
import kotlin.math.sin

private val BgObsidian = Color(0xFF000000)
private val CardSurface = Color(0xFF0C0A05)
private val CardSelected = Color(0xFF1E1707)
private val PillSurface = Color(0xFF141007)
private val TextCream = Color(0xFFFFF9E6)
private val TextMuted = Color(0xFFA69363)
private val TextDim = Color(0xFF6B5D3B)

private enum class SortMode(val label: String) {
    DATE("Recent"),
    NAME("Name"),
    SIZE("Largest")
}

private enum class EntryKind {
    FOLDER, VIDEO, SUBTITLE, IMAGE, AUDIO, ARCHIVE, FILE
}

private data class FileEntry(
    val file: File,
    val name: String,
    val isDir: Boolean,
    val size: Long,
    val lastModified: Long,
    val kind: EntryKind
)

private data class FolderStats(val fileCount: Int, val totalBytes: Long)

private val thumbCache = object : LruCache<String, ImageBitmap>(96) {}
private val dirListingCache = ConcurrentHashMap<String, List<FileEntry>>()
private val childCountCache = ConcurrentHashMap<String, Int>()
private val browserCacheVersion = MutableStateFlow(0L)

fun invalidateBrowserCaches() {
    dirListingCache.clear()
    childCountCache.clear()
    browserCacheVersion.value = browserCacheVersion.value + 1L
}

private fun mimeTypeForFile(file: File): String {
    val ext = file.extension.lowercase(Locale.ROOT)
    return when (ext) {
        "apk" -> "application/vnd.android.package-archive"
        "mp4", "m4v", "mkv", "mov", "avi", "webm", "ts", "3gp" -> "video/*"
        "jpg", "jpeg", "png", "webp", "gif", "heic", "heif", "bmp" -> "image/*"
        "mp3", "flac", "wav", "m4a", "ogg", "opus", "aac" -> "audio/*"
        "pdf" -> "application/pdf"
        "txt", "log", "json", "md", "csv", "xml" -> "text/plain"
        "zip" -> "application/zip"
        else -> MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext) ?: "*/*"
    }
}

private fun openFileExternally(context: Context, file: File) {
    if (!file.exists()) {
        Toast.makeText(context, "File no longer exists", Toast.LENGTH_SHORT).show()
        invalidateBrowserCaches()
        return
    }
    val ext = file.extension.lowercase(Locale.ROOT)
    if (ext == "apk") {
        if (!ApkInstaller.canInstallPackages(context)) {
            Toast.makeText(context, "Enable 'Install unknown apps' for QuickPush, then tap APK again", Toast.LENGTH_LONG).show()
            try {
                val permIntent = Intent(
                    Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:${context.packageName}")
                ).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                context.startActivity(permIntent)
            } catch (_: Throwable) {
            }
            return
        }
        Toast.makeText(context, "Installing ${file.name}…", Toast.LENGTH_SHORT).show()
        val appCtx = context.applicationContext
        Thread {
            ApkInstaller.install(appCtx, file)
        }.apply {
            isDaemon = true
            start()
        }
        return
    }
    try {
        val uri = FileProvider.getUriForFile(context, "${context.packageName}.fileprovider", file)
        val mime = mimeTypeForFile(file)
        val viewIntent = Intent(Intent.ACTION_VIEW).apply {
            setDataAndType(uri, mime)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(viewIntent)
    } catch (_: Throwable) {
        Toast.makeText(context, "No app available to open ${file.name}", Toast.LENGTH_SHORT).show()
    }
}

private fun classifyName(name: String, isDir: Boolean): EntryKind {
    if (isDir) return EntryKind.FOLDER
    val dot = name.lastIndexOf('.')
    val ext = if (dot >= 0) name.substring(dot + 1).lowercase(Locale.ROOT) else ""
    return when (ext) {
        "mp4", "mkv", "mov", "avi", "webm", "ts", "m4v", "3gp" -> EntryKind.VIDEO
        "srt", "ass", "ssa", "vtt", "sub", "idx" -> EntryKind.SUBTITLE
        "jpg", "jpeg", "png", "webp", "gif", "heic", "heif", "bmp", "dng" -> EntryKind.IMAGE
        "mp3", "flac", "wav", "m4a", "ogg", "opus", "aac" -> EntryKind.AUDIO
        "zip", "rar", "7z", "tar", "gz", "apk" -> EntryKind.ARCHIVE
        else -> EntryKind.FILE
    }
}

/**
 * Fast single-pass directory scan using NIO DirectoryStream + BasicFileAttributes
 * (avoids calling subfolder .list() or multiple stat() syscalls per file).
 */
private fun scanDirectoryFast(dir: File): List<FileEntry> {
    val out = ArrayList<FileEntry>()
    try {
        if (android.os.Build.VERSION.SDK_INT >= 26) {
            Files.newDirectoryStream(dir.toPath()).use { stream ->
                for (path in stream) {
                    val name = path.fileName?.toString() ?: continue
                    try {
                        val attrs = Files.readAttributes(path, BasicFileAttributes::class.java)
                        val isDir = attrs.isDirectory
                        out += FileEntry(
                            file = path.toFile(),
                            name = name,
                            isDir = isDir,
                            size = if (isDir) 0L else attrs.size(),
                            lastModified = attrs.lastModifiedTime().toMillis(),
                            kind = classifyName(name, isDir)
                        )
                    } catch (_: Throwable) {
                        val f = path.toFile()
                        val isDir = f.isDirectory
                        out += FileEntry(
                            file = f,
                            name = name,
                            isDir = isDir,
                            size = if (isDir) 0L else f.length(),
                            lastModified = f.lastModified(),
                            kind = classifyName(name, isDir)
                        )
                    }
                }
            }
            return out
        }
    } catch (_: Throwable) {
    }
    val raw = dir.listFiles() ?: return emptyList()
    for (f in raw) {
        val isDir = f.isDirectory
        val name = f.name
        out += FileEntry(
            file = f,
            name = name,
            isDir = isDir,
            size = if (isDir) 0L else f.length(),
            lastModified = f.lastModified(),
            kind = classifyName(name, isDir)
        )
    }
    return out
}

private fun sortAndFilter(
    raw: List<FileEntry>,
    sortMode: SortMode,
    searchQuery: String,
    showHidden: Boolean
): List<FileEntry> {
    val q = searchQuery.trim().lowercase(Locale.ROOT)
    val filtered = raw.filter { e ->
        (showHidden || !e.name.startsWith(".")) &&
            (q.isEmpty() || e.name.lowercase(Locale.ROOT).contains(q))
    }
    return filtered.sortedWith(
        Comparator { a, b ->
            if (a.isDir != b.isDir) {
                if (a.isDir) -1 else 1
            } else {
                when (sortMode) {
                    SortMode.DATE -> b.lastModified.compareTo(a.lastModified)
                    SortMode.NAME -> a.name.lowercase(Locale.ROOT).compareTo(b.name.lowercase(Locale.ROOT))
                    SortMode.SIZE -> b.size.compareTo(a.size)
                }
            }
        }
    )
}

private fun formatBytes(bytes: Long): String {
    if (bytes < 1024L) return "$bytes B"
    val kb = bytes / 1024.0
    if (kb < 1024.0) return String.format(Locale.US, "%.1f KB", kb)
    val mb = kb / 1024.0
    if (mb < 1024.0) return String.format(Locale.US, "%.1f MB", mb)
    val gb = mb / 1024.0
    return String.format(Locale.US, "%.2f GB", gb)
}

private fun formatDate(ms: Long): String {
    if (ms <= 0L) return ""
    return SimpleDateFormat("MMM d, HH:mm", Locale.US).format(Date(ms))
}

@Suppress("DEPRECATION")
@Composable
private fun rememberThumbnail(entry: FileEntry): ImageBitmap? {
    val key = "${entry.file.absolutePath}:${entry.lastModified}"
    return produceState<ImageBitmap?>(initialValue = thumbCache.get(key), key1 = key) {
        if (value != null) return@produceState
        if (entry.kind != EntryKind.IMAGE && entry.kind != EntryKind.VIDEO) return@produceState
        value = withContext(Dispatchers.IO) {
            try {
                val bmp = when (entry.kind) {
                    EntryKind.IMAGE -> {
                        val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                        BitmapFactory.decodeFile(entry.file.absolutePath, opts)
                        var sample = 1
                        while (opts.outWidth / sample > 160 || opts.outHeight / sample > 160) {
                            sample *= 2
                        }
                        BitmapFactory.decodeFile(
                            entry.file.absolutePath,
                            BitmapFactory.Options().apply { inSampleSize = sample }
                        )
                    }
                    EntryKind.VIDEO -> ThumbnailUtils.createVideoThumbnail(
                        entry.file.absolutePath,
                        MediaStore.Images.Thumbnails.MINI_KIND
                    )
                    else -> null
                }
                bmp?.asImageBitmap()?.also { thumbCache.put(key, it) }
            } catch (_: Throwable) {
                null
            }
        }
    }.value
}

@Composable
private fun rememberFolderChildCount(dir: File): Int? {
    val path = dir.absolutePath
    return produceState<Int?>(initialValue = childCountCache[path], key1 = path) {
        if (value != null) return@produceState
        value = withContext(Dispatchers.IO) {
            val count = try {
                if (android.os.Build.VERSION.SDK_INT >= 26) {
                    var c = 0
                    Files.newDirectoryStream(dir.toPath()).use { s ->
                        for (p in s) {
                            val n = p.fileName?.toString() ?: continue
                            if (!n.startsWith(".")) c++
                        }
                    }
                    c
                } else {
                    dir.list()?.count { !it.startsWith(".") } ?: 0
                }
            } catch (_: Throwable) {
                0
            }
            childCountCache[path] = count
            count
        }
    }.value
}

@Composable
fun FileBrowserScreen(
    hasStoragePermission: Boolean,
    onRequestStoragePermission: () -> Unit,
    onPush: (paths: List<String>, wrapFolder: String?) -> Unit,
    openSlimmerInitially: Boolean = false,
    onSlimmerOpened: () -> Unit = {},
    openReceivedInitially: Boolean = false,
    onReceivedOpened: () -> Unit = {}
) {
    val rootFile = remember { Environment.getExternalStorageDirectory() }
    val appContext = androidx.compose.ui.platform.LocalContext.current
    val scope = rememberCoroutineScope()
    var receiveFolderRel by remember { mutableStateOf(Prefs(appContext).receiveFolder) }
    val receivedDir = remember(rootFile, receiveFolderRel) { File(rootFile, receiveFolderRel) }
    var currentDir by remember { mutableStateOf(rootFile) }
    var lastNonReceivedDir by remember { mutableStateOf<File?>(null) }
    var sortMode by remember { mutableStateOf(SortMode.DATE) }
    var searchOpen by remember { mutableStateOf(false) }
    var showSettings by remember { mutableStateOf(false) }
    var showSlimmer by remember { mutableStateOf(openSlimmerInitially) }
    var linkStatus by remember { mutableStateOf(LinkStatus.CHECKING) }
    val cacheVer by browserCacheVersion.collectAsState()

    val isInReceived = remember(currentDir, receivedDir) {
        val cur = currentDir.absolutePath
        val rec = receivedDir.absolutePath
        cur == rec || cur.startsWith("$rec/")
    }

    LaunchedEffect(openSlimmerInitially) {
        if (openSlimmerInitially) {
            showSlimmer = true
            onSlimmerOpened()
        }
    }

    LaunchedEffect(openReceivedInitially, receivedDir) {
        if (openReceivedInitially) {
            showSlimmer = false
            if (!isInReceived) {
                lastNonReceivedDir = currentDir
            }
            withContext(Dispatchers.IO) { receivedDir.mkdirs() }
            currentDir = receivedDir
            onReceivedOpened()
        }
    }

    if (showSlimmer) {
        SlimmerScreen(onBack = { showSlimmer = false })
        return
    }

    LaunchedEffect(showSettings) {
        if (showSettings) return@LaunchedEffect
        while (isActive) {
            linkStatus = withContext(Dispatchers.IO) {
                TransferService.probeLink(appContext)
            }
            delay(4000)
        }
    }

    if (showSettings) {
        SettingsDialog(
            prefs = remember { Prefs(appContext) },
            onDismiss = {
                receiveFolderRel = Prefs(appContext).receiveFolder
                showSettings = false
            }
        )
    }
    var searchQuery by remember { mutableStateOf("") }
    val showHidden by remember { mutableStateOf(false) }

    val selected = remember { mutableStateMapOf<String, File>() }
    val folderStatsCache = remember { mutableStateMapOf<String, FolderStats>() }
    var wrapInParentFolder by remember { mutableStateOf(true) }

    val dirPath = currentDir.absolutePath
    val isSubfolder = dirPath != rootFile.absolutePath

    BackHandler(enabled = searchOpen || isSubfolder || selected.isNotEmpty()) {
        when {
            searchOpen -> {
                searchOpen = false
                searchQuery = ""
            }
            isSubfolder -> {
                currentDir = currentDir.parentFile ?: rootFile
            }
            selected.isNotEmpty() -> selected.clear()
        }
    }

    var rawEntries by remember(dirPath) {
        mutableStateOf<List<FileEntry>?>(dirListingCache[dirPath])
    }

    LaunchedEffect(dirPath, hasStoragePermission, cacheVer) {
        if (!hasStoragePermission) {
            rawEntries = emptyList()
            return@LaunchedEffect
        }
        val fresh = withContext(Dispatchers.IO) {
            scanDirectoryFast(currentDir)
        }
        dirListingCache[dirPath] = fresh
        rawEntries = fresh
    }

    val isLoading = rawEntries == null
    val entries = remember(rawEntries, sortMode, searchQuery, showHidden) {
        val list = rawEntries ?: return@remember emptyList()
        sortAndFilter(list, sortMode, searchQuery, showHidden)
    }

    // Compute recursive stats for any selected folders in the background
    val selectedKeys = selected.keys.toList()
    LaunchedEffect(selectedKeys) {
        for (path in selectedKeys) {
            val f = selected[path] ?: continue
            if (f.isDirectory && !folderStatsCache.containsKey(path)) {
                val stats = withContext(Dispatchers.IO) {
                    var count = 0
                    var bytes = 0L
                    f.walkTopDown().forEach { child ->
                        if (child.isFile) {
                            count++
                            bytes += child.length()
                        }
                    }
                    FolderStats(count, bytes)
                }
                folderStatsCache[path] = stats
            }
        }
    }

    val goldBrush = Brush.linearGradient(GoldColors)
    val goldHorizontal = Brush.horizontalGradient(GoldColors)

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(BgObsidian)
            .statusBarsPadding()
            .navigationBarsPadding()
    ) {
        // Subtle radial ambient top glow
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
            // ---------- Top Header: QUICKPUSH + [Received] [Search] [SLIM] ----------
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 12.dp, vertical = 14.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Column(
                    modifier = Modifier
                        .weight(1f)
                        .clickable { showSettings = true }
                        .padding(end = 6.dp)
                ) {
                    Text(
                        text = "QUICKPUSH",
                        style = TextStyle(
                            brush = goldBrush,
                            fontSize = 22.sp,
                            fontWeight = FontWeight.ExtraBold,
                            letterSpacing = 2.5.sp
                        ),
                        maxLines = 1,
                        softWrap = false
                    )
                    val (dotColor, statusText) = when (linkStatus) {
                        LinkStatus.USB -> Color(0xFFFFD700) to "USB Ready  ⚙"
                        LinkStatus.WIFI -> Color(0xFFE6B422) to "Wi-Fi · Tailscale  ⚙"
                        LinkStatus.OFFLINE -> Color(0xFF6B5D3B) to "PC Offline  ⚙"
                        LinkStatus.CHECKING -> Color(0xFFA69363) to "Checking…  ⚙"
                    }
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        modifier = Modifier.padding(top = 2.dp)
                    ) {
                        Box(
                            modifier = Modifier
                                .size(7.dp)
                                .clip(CircleShape)
                                .background(dotColor)
                        )
                        Text(
                            text = statusText,
                            color = if (linkStatus == LinkStatus.OFFLINE) TextDim else TextMuted,
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Medium,
                            maxLines = 1,
                            overflow = TextOverflow.Ellipsis
                        )
                    }
                }

                Row(
                    horizontalArrangement = Arrangement.spacedBy(5.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    TopPrimaryActionButton(
                        text = "Received",
                        active = isInReceived,
                        onClick = {
                            if (isInReceived) {
                                currentDir = lastNonReceivedDir ?: rootFile
                                searchQuery = ""
                            } else {
                                lastNonReceivedDir = currentDir
                                scope.launch {
                                    withContext(Dispatchers.IO) { receivedDir.mkdirs() }
                                    currentDir = receivedDir
                                    searchQuery = ""
                                }
                            }
                        }
                    )
                    TopPrimaryActionButton(
                        text = if (searchOpen) "Close" else "Search",
                        active = searchOpen,
                        onClick = {
                            searchOpen = !searchOpen
                            if (!searchOpen) searchQuery = ""
                        }
                    )
                    TopPrimaryActionButton(
                        text = "SLIM",
                        active = showSlimmer,
                        onClick = { showSlimmer = true }
                    )
                }
            }

            // ---------- Optional Search Bar ----------
            AnimatedVisibility(
                visible = searchOpen,
                enter = expandVertically() + fadeIn(),
                exit = shrinkVertically() + fadeOut()
            ) {
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 20.dp, vertical = 4.dp)
                        .clip(RoundedCornerShape(14.dp))
                        .background(CardSurface)
                        .border(1.dp, GoldDeep.copy(alpha = 0.5f), RoundedCornerShape(14.dp))
                        .padding(horizontal = 16.dp, vertical = 12.dp)
                ) {
                    if (searchQuery.isEmpty()) {
                        Text(
                            text = "Filter files or folders in ${currentDir.name.ifEmpty { "storage" }}…",
                            color = TextDim,
                            fontSize = 14.sp
                        )
                    }
                    BasicTextField(
                        value = searchQuery,
                        onValueChange = { searchQuery = it },
                        singleLine = true,
                        textStyle = TextStyle(color = TextCream, fontSize = 14.sp),
                        cursorBrush = SolidColor(GoldMain),
                        modifier = Modifier.fillMaxWidth()
                    )
                }
            }

            if (!hasStoragePermission) {
                PermissionCard(onGrant = onRequestStoragePermission)
            } else {
                // ---------- Quick Jump Storage Hubs ----------
                QuickJumpRow(
                    rootFile = rootFile,
                    currentDir = currentDir,
                    onJump = { target ->
                        currentDir = target
                        searchQuery = ""
                    }
                )

                // ---------- Interactive Breadcrumb + Sort + All Row ----------
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(start = 20.dp, end = 16.dp, top = 4.dp, bottom = 4.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp)
                ) {
                    BreadcrumbBar(
                        rootFile = rootFile,
                        currentDir = currentDir,
                        onNavigate = { target ->
                            currentDir = target
                            searchQuery = ""
                        },
                        modifier = Modifier.weight(1f)
                    )
                    ActionChip(
                        text = "⇅ ${sortMode.label}",
                        active = false,
                        onClick = {
                            sortMode = when (sortMode) {
                                SortMode.DATE -> SortMode.NAME
                                SortMode.NAME -> SortMode.SIZE
                                SortMode.SIZE -> SortMode.DATE
                            }
                        }
                    )
                    if (!isLoading && entries.isNotEmpty()) {
                        val allCurrentSelected = entries.all { selected.containsKey(it.file.absolutePath) }
                        ActionChip(
                            text = if (allCurrentSelected) "None" else "All",
                            active = allCurrentSelected,
                            onClick = {
                                if (allCurrentSelected) {
                                    entries.forEach { selected.remove(it.file.absolutePath) }
                                } else {
                                    entries.forEach { selected[it.file.absolutePath] = it.file }
                                }
                            }
                        )
                    }
                }

                if (isInReceived && selected.isEmpty() && entries.isNotEmpty()) {
                    Text(
                        text = "Tap any file to open or install  ·  Hold or tap ○ to select",
                        color = GoldDeep,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Medium,
                        modifier = Modifier.padding(horizontal = 20.dp, vertical = 2.dp)
                    )
                }

                // ---------- Animated Folder Content / Loading View ----------
                AnimatedContent(
                    targetState = Pair(dirPath, isLoading),
                    transitionSpec = {
                        fadeIn(tween(160)) togetherWith fadeOut(tween(110))
                    },
                    modifier = Modifier
                        .weight(1f)
                        .fillMaxWidth(),
                    label = "folderContent"
                ) { (_, loading) ->
                    if (loading) {
                        DirectoryLoadingView(folderName = currentDir.name.ifEmpty { "Storage" })
                    } else if (entries.isEmpty()) {
                        Box(
                            modifier = Modifier.fillMaxSize(),
                            contentAlignment = Alignment.Center
                        ) {
                            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                                Text(
                                    text = when {
                                        searchQuery.isNotEmpty() -> "No matches found"
                                        isInReceived -> "No received files yet"
                                        else -> "Empty folder"
                                    },
                                    color = TextMuted,
                                    fontSize = 16.sp,
                                    fontWeight = FontWeight.SemiBold
                                )
                                Text(
                                    text = if (isInReceived) receiveFolderRel else currentDir.name.ifEmpty { "Internal Storage" },
                                    color = TextDim,
                                    fontSize = 13.sp,
                                    modifier = Modifier.padding(top = 4.dp)
                                )
                            }
                        }
                    } else {
                        LazyColumn(
                            modifier = Modifier.fillMaxSize(),
                            contentPadding = PaddingValues(
                                start = 16.dp,
                                end = 16.dp,
                                top = 6.dp,
                                bottom = 140.dp
                            ),
                            verticalArrangement = Arrangement.spacedBy(8.dp)
                        ) {
                            items(entries, key = { it.file.absolutePath }) { entry ->
                                val path = entry.file.absolutePath
                                val isSelected = selected.containsKey(path)
                                val folderStats = folderStatsCache[path]
                                FileEntryRow(
                                    entry = entry,
                                    isSelected = isSelected,
                                    folderStats = folderStats,
                                    onRowClick = {
                                        if (entry.isDir) {
                                            currentDir = entry.file
                                            searchQuery = ""
                                        } else if (isInReceived && selected.isEmpty()) {
                                            openFileExternally(appContext, entry.file)
                                        } else {
                                            if (isSelected) selected.remove(path) else selected[path] = entry.file
                                        }
                                    },
                                    onToggleSelect = {
                                        if (isSelected) selected.remove(path) else selected[path] = entry.file
                                    }
                                )
                            }
                        }
                    }
                }
            }
        }

        // ---------- Floating Gold Bottom Action Dock ----------
        if (hasStoragePermission && (selected.isNotEmpty() || isSubfolder)) {
            val selectedFiles = selected.values.toList()
            val selFolders = selectedFiles.count { it.isDirectory }
            val selDirectFiles = selectedFiles.count { it.isFile }
            var totalResolvedFiles = selDirectFiles
            var totalBytes = selectedFiles.filter { it.isFile }.sumOf { it.length() }
            for (f in selectedFiles) {
                if (f.isDirectory) {
                    val st = folderStatsCache[f.absolutePath]
                    if (st != null) {
                        totalResolvedFiles += st.fileCount
                        totalBytes += st.totalBytes
                    }
                }
            }

            val canWrapInParent = isSubfolder && selected.size > 1
            Box(
                modifier = Modifier
                    .align(Alignment.BottomCenter)
                    .fillMaxWidth()
                    .background(
                        Brush.verticalGradient(
                            listOf(Color.Transparent, BgObsidian.copy(alpha = 0.92f), BgObsidian)
                        )
                    )
                    .padding(horizontal = 16.dp, vertical = 12.dp)
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(22.dp))
                        .background(Color(0xFF120E05))
                        .border(1.dp, goldHorizontal, RoundedCornerShape(22.dp))
                        .padding(14.dp),
                    verticalArrangement = Arrangement.spacedBy(10.dp)
                ) {
                    if (selected.isNotEmpty()) {
                        var confirmDelete by remember(dirPath, selected.size) { mutableStateOf(false) }
                        LaunchedEffect(confirmDelete) {
                            if (confirmDelete) {
                                delay(4000)
                                confirmDelete = false
                            }
                        }

                        if (canWrapInParent) {
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .clip(RoundedCornerShape(10.dp))
                                    .background(if (wrapInParentFolder) Color(0xFF241C08) else Color(0xFF0A0803))
                                    .border(
                                        1.dp,
                                        if (wrapInParentFolder) GoldDeep.copy(alpha = 0.6f) else GoldDark.copy(alpha = 0.2f),
                                        RoundedCornerShape(10.dp)
                                    )
                                    .clickable { wrapInParentFolder = !wrapInParentFolder }
                                    .padding(horizontal = 12.dp, vertical = 8.dp),
                                verticalAlignment = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.SpaceBetween
                            ) {
                                Text(
                                    text = "Place inside \"${currentDir.name}/\" folder on PC",
                                    color = if (wrapInParentFolder) GoldLight else TextMuted,
                                    fontSize = 12.sp,
                                    fontWeight = FontWeight.Medium,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis,
                                    modifier = Modifier.weight(1f)
                                )
                                Text(
                                    text = if (wrapInParentFolder) "ON" else "OFF",
                                    color = if (wrapInParentFolder) GoldMain else TextDim,
                                    fontSize = 12.sp,
                                    fontWeight = FontWeight.Bold,
                                    modifier = Modifier.padding(start = 8.dp)
                                )
                            }
                        }

                        // Secondary utility row: Select All/None, Open (single file), Delete (in Received)
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .horizontalScroll(rememberScrollState()),
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            if (entries.isNotEmpty()) {
                                val allCurrentSelected = entries.all { selected.containsKey(it.file.absolutePath) }
                                ActionChip(
                                    text = if (allCurrentSelected) "Deselect All" else "Select All (${entries.size})",
                                    active = allCurrentSelected,
                                    onClick = {
                                        if (allCurrentSelected) {
                                            entries.forEach { selected.remove(it.file.absolutePath) }
                                        } else {
                                            entries.forEach { selected[it.file.absolutePath] = it.file }
                                        }
                                    }
                                )
                            }
                            val singleFile = if (selected.size == 1) selected.values.firstOrNull()?.takeIf { it.isFile } else null
                            if (singleFile != null) {
                                ActionChip(
                                    text = if (singleFile.extension.equals("apk", ignoreCase = true)) "Install APK" else "Open",
                                    active = true,
                                    onClick = { openFileExternally(appContext, singleFile) }
                                )
                            }
                            if (isInReceived) {
                                ActionChip(
                                    text = if (confirmDelete) "Confirm Delete?" else "Delete",
                                    active = confirmDelete,
                                    onClick = {
                                        if (!confirmDelete) {
                                            confirmDelete = true
                                        } else {
                                            confirmDelete = false
                                            val toDelete = selected.values.toList()
                                            selected.clear()
                                            scope.launch {
                                                withContext(Dispatchers.IO) {
                                                    toDelete.forEach { f ->
                                                        try {
                                                            if (f.isDirectory) f.deleteRecursively() else f.delete()
                                                        } catch (_: Throwable) {}
                                                    }
                                                }
                                                invalidateBrowserCaches()
                                            }
                                        }
                                    }
                                )
                            }
                        }

                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                val parts = ArrayList<String>()
                                if (selFolders > 0) parts += "$selFolders folder" + if (selFolders > 1) "s" else ""
                                if (selDirectFiles > 0) parts += "$selDirectFiles file" + if (selDirectFiles > 1) "s" else ""
                                Text(
                                    text = parts.joinToString(", "),
                                    color = TextCream,
                                    fontSize = 15.sp,
                                    fontWeight = FontWeight.Bold
                                )
                                Text(
                                    text = "$totalResolvedFiles total file" +
                                        (if (totalResolvedFiles == 1) "" else "s") +
                                        "  •  ${formatBytes(totalBytes)}",
                                    color = GoldDeep,
                                    fontSize = 12.sp,
                                    fontWeight = FontWeight.Medium
                                )
                            }

                            Row(
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                                verticalAlignment = Alignment.CenterVertically
                            ) {
                                Box(
                                    modifier = Modifier
                                        .clip(RoundedCornerShape(14.dp))
                                        .background(Color(0xFF1F190B))
                                        .border(1.dp, GoldDark.copy(alpha = 0.4f), RoundedCornerShape(14.dp))
                                        .clickable { selected.clear() }
                                        .padding(horizontal = 14.dp, vertical = 12.dp),
                                    contentAlignment = Alignment.Center
                                ) {
                                    Text(
                                        text = "Clear",
                                        color = TextMuted,
                                        fontSize = 13.sp,
                                        fontWeight = FontWeight.SemiBold
                                    )
                                }

                                Box(
                                    modifier = Modifier
                                        .clip(RoundedCornerShape(14.dp))
                                        .background(goldHorizontal)
                                        .clickable {
                                            val wrap = if (canWrapInParent && wrapInParentFolder) currentDir.name else null
                                            onPush(selected.keys.toList(), wrap)
                                        }
                                        .padding(horizontal = 20.dp, vertical = 12.dp),
                                    contentAlignment = Alignment.Center
                                ) {
                                    Text(
                                        text = "PUSH TO PC",
                                        color = Color(0xFF0A0700),
                                        fontSize = 14.sp,
                                        fontWeight = FontWeight.ExtraBold,
                                        letterSpacing = 1.sp
                                    )
                                }
                            }
                        }
                    } else if (isSubfolder) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.SpaceBetween
                        ) {
                            Column(modifier = Modifier.weight(1f).padding(end = 12.dp)) {
                                Text(
                                    text = currentDir.name,
                                    color = TextCream,
                                    fontSize = 15.sp,
                                    fontWeight = FontWeight.Bold,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis
                                )
                                Text(
                                    text = "Send entire folder & subfolders to PC",
                                    color = TextMuted,
                                    fontSize = 12.sp
                                )
                            }

                            Box(
                                modifier = Modifier
                                    .clip(RoundedCornerShape(14.dp))
                                    .background(goldHorizontal)
                                    .clickable {
                                        onPush(listOf(currentDir.absolutePath), null)
                                    }
                                    .padding(horizontal = 18.dp, vertical = 12.dp),
                                contentAlignment = Alignment.Center
                            ) {
                                Text(
                                    text = "PUSH FOLDER",
                                    color = Color(0xFF0A0700),
                                    fontSize = 13.sp,
                                    fontWeight = FontWeight.ExtraBold,
                                    letterSpacing = 0.8.sp
                                )
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun DirectoryLoadingView(folderName: String) {
    val inf = rememberInfiniteTransition(label = "dirLoad")
    val phase by inf.animateFloat(
        initialValue = 0f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(tween(1100, easing = LinearEasing), RepeatMode.Restart),
        label = "phase"
    )
    val shimmer by inf.animateFloat(
        initialValue = 0.25f,
        targetValue = 0.7f,
        animationSpec = infiniteRepeatable(tween(650, easing = LinearEasing), RepeatMode.Reverse),
        label = "shimmer"
    )

    Column(
        modifier = Modifier
            .fillMaxSize()
            .padding(horizontal = 16.dp, vertical = 8.dp),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        // Sleek dual-arc gold spinner + folder name header
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 18.dp),
            horizontalArrangement = Arrangement.Center,
            verticalAlignment = Alignment.CenterVertically
        ) {
            Canvas(modifier = Modifier.size(32.dp)) {
                val sw = 3.2.dp.toPx()
                val brush = Brush.linearGradient(GoldColors)
                drawCircle(
                    color = GoldDark.copy(alpha = 0.2f),
                    style = Stroke(width = sw)
                )
                val sweep = 95f + 45f * sin(phase * 2f * PI.toFloat())
                drawArc(
                    brush = brush,
                    startAngle = phase * 360f,
                    sweepAngle = sweep,
                    useCenter = false,
                    style = Stroke(width = sw, cap = StrokeCap.Round)
                )
                drawArc(
                    brush = brush,
                    startAngle = phase * 360f + 180f,
                    sweepAngle = sweep * 0.75f,
                    useCenter = false,
                    alpha = 0.75f,
                    style = Stroke(width = sw * 0.85f, cap = StrokeCap.Round)
                )
            }
            Spacer(modifier = Modifier.width(14.dp))
            Text(
                text = "Opening $folderName…",
                color = GoldLight,
                fontSize = 14.sp,
                fontWeight = FontWeight.SemiBold
            )
        }

        // Shimmering placeholder skeleton rows
        repeat(5) { idx ->
            val rowAlpha = (shimmer - idx * 0.06f).coerceIn(0.15f, 0.75f)
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(vertical = 4.dp)
                    .clip(RoundedCornerShape(16.dp))
                    .background(CardSurface.copy(alpha = 0.85f))
                    .border(1.dp, GoldDark.copy(alpha = 0.16f * rowAlpha), RoundedCornerShape(16.dp))
                    .padding(horizontal = 14.dp, vertical = 12.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Box(
                    modifier = Modifier
                        .size(48.dp)
                        .clip(RoundedCornerShape(12.dp))
                        .background(GoldDark.copy(alpha = 0.18f * rowAlpha))
                )
                Spacer(modifier = Modifier.width(14.dp))
                Column(modifier = Modifier.weight(1f)) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth(0.55f - (idx % 3) * 0.1f)
                            .height(14.dp)
                            .clip(RoundedCornerShape(6.dp))
                            .background(GoldMain.copy(alpha = 0.22f * rowAlpha))
                    )
                    Spacer(modifier = Modifier.height(8.dp))
                    Box(
                        modifier = Modifier
                            .fillMaxWidth(0.35f)
                            .height(10.dp)
                            .clip(RoundedCornerShape(5.dp))
                            .background(GoldDark.copy(alpha = 0.18f * rowAlpha))
                    )
                }
            }
        }
    }
}

@Composable
private fun TopPrimaryActionButton(
    text: String,
    active: Boolean,
    modifier: Modifier = Modifier,
    onClick: () -> Unit
) {
    val bg by animateColorAsState(if (active) Color(0xFF2B2109) else PillSurface, tween(150), label = "topBtnBg")
    val borderColor by animateColorAsState(
        if (active) GoldMain else GoldDark.copy(alpha = 0.45f),
        tween(150),
        label = "topBtnBorder"
    )
    Box(
        modifier = modifier
            .clip(RoundedCornerShape(12.dp))
            .background(bg)
            .border(if (active) 1.5.dp else 1.dp, borderColor, RoundedCornerShape(12.dp))
            .clickable(onClick = onClick)
            .padding(horizontal = 9.dp, vertical = 10.dp),
        contentAlignment = Alignment.Center
    ) {
        Text(
            text = text,
            color = if (active) GoldLight else TextCream,
            fontSize = 12.sp,
            fontWeight = FontWeight.Bold,
            maxLines = 1,
            softWrap = false
        )
    }
}

@Composable
private fun ActionChip(text: String, active: Boolean, onClick: () -> Unit) {
    val bg by animateColorAsState(if (active) Color(0xFF2B2109) else PillSurface, tween(150), label = "chipBg")
    val borderColor by animateColorAsState(
        if (active) GoldMain else GoldDark.copy(alpha = 0.35f),
        tween(150),
        label = "chipBorder"
    )
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(50))
            .background(bg)
            .border(1.dp, borderColor, RoundedCornerShape(50))
            .clickable(onClick = onClick)
            .padding(horizontal = 12.dp, vertical = 7.dp),
        contentAlignment = Alignment.Center
    ) {
        Text(
            text = text,
            color = if (active) GoldLight else TextMuted,
            fontSize = 12.sp,
            fontWeight = FontWeight.SemiBold
        )
    }
}

@Composable
private fun QuickJumpRow(rootFile: File, currentDir: File, onJump: (File) -> Unit) {
    val hubs = remember(rootFile) {
        val candidates = listOf(
            "Internal" to rootFile,
            "Download" to File(rootFile, "Download"),
            "Movies" to File(rootFile, "Movies"),
            "DCIM" to File(rootFile, "DCIM"),
            "Camera" to File(rootFile, "DCIM/Camera"),
            "Pictures" to File(rootFile, "Pictures"),
            "Music" to File(rootFile, "Music"),
            "Documents" to File(rootFile, "Documents")
        )
        candidates.filter { it.second.exists() && it.second.isDirectory }
    }

    Row(
        modifier = Modifier
            .fillMaxWidth()
            .horizontalScroll(rememberScrollState())
            .padding(horizontal = 16.dp, vertical = 6.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp)
    ) {
        for ((label, dir) in hubs) {
            val active = if (dir == rootFile) {
                currentDir.absolutePath == rootFile.absolutePath
            } else {
                currentDir.absolutePath == dir.absolutePath ||
                    currentDir.absolutePath.startsWith(dir.absolutePath + "/")
            }
            val bg by animateColorAsState(
                if (active) Color(0xFF261D07) else Color(0xFF0E0B05),
                tween(150),
                label = "hubBg"
            )
            Box(
                modifier = Modifier
                    .clip(RoundedCornerShape(12.dp))
                    .background(bg)
                    .border(
                        width = 1.dp,
                        brush = if (active) Brush.horizontalGradient(GoldColors)
                        else SolidColor(GoldDark.copy(alpha = 0.25f)),
                        shape = RoundedCornerShape(12.dp)
                    )
                    .clickable { onJump(dir) }
                    .padding(horizontal = 14.dp, vertical = 8.dp)
            ) {
                Text(
                    text = label,
                    color = if (active) GoldLight else TextMuted,
                    fontSize = 13.sp,
                    fontWeight = if (active) FontWeight.Bold else FontWeight.Medium
                )
            }
        }
    }
}

@Composable
private fun BreadcrumbBar(
    rootFile: File,
    currentDir: File,
    onNavigate: (File) -> Unit,
    modifier: Modifier = Modifier
) {
    val segments = remember(rootFile, currentDir) {
        val list = ArrayList<Pair<String, File>>()
        list += "Storage" to rootFile
        val rootPath = rootFile.absolutePath
        val curPath = currentDir.absolutePath
        if (curPath.startsWith(rootPath) && curPath.length > rootPath.length) {
            val rel = curPath.substring(rootPath.length).trim('/')
            if (rel.isNotEmpty()) {
                var acc = rootFile
                for (part in rel.split('/')) {
                    acc = File(acc, part)
                    list += part to acc
                }
            }
        }
        list
    }
    val scrollState = rememberScrollState()
    LaunchedEffect(segments.size) {
        scrollState.animateScrollTo(scrollState.maxValue)
    }

    Row(
        modifier = modifier
            .horizontalScroll(scrollState)
            .padding(vertical = 4.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        segments.forEachIndexed { idx, (name, file) ->
            val isLast = idx == segments.lastIndex
            Text(
                text = name,
                color = if (isLast) GoldMain else TextMuted,
                fontSize = 13.sp,
                fontWeight = if (isLast) FontWeight.Bold else FontWeight.Medium,
                modifier = Modifier
                    .clip(RoundedCornerShape(6.dp))
                    .clickable { onNavigate(file) }
                    .padding(horizontal = 4.dp, vertical = 2.dp)
            )
            if (!isLast) {
                Text(
                    text = "›",
                    color = GoldDark,
                    fontSize = 15.sp,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.padding(horizontal = 4.dp)
                )
            }
        }
    }
}

@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun FileEntryRow(
    entry: FileEntry,
    isSelected: Boolean,
    folderStats: FolderStats?,
    onRowClick: () -> Unit,
    onToggleSelect: () -> Unit
) {
    val bg by animateColorAsState(
        if (isSelected) CardSelected else CardSurface,
        tween(150),
        label = "rowBg"
    )
    val scale by animateFloatAsState(if (isSelected) 0.99f else 1f, tween(120), label = "rowScale")
    val thumb = rememberThumbnail(entry)
    val childCount = if (entry.isDir) rememberFolderChildCount(entry.file) else null

    Row(
        modifier = Modifier
            .fillMaxWidth()
            .scale(scale)
            .clip(RoundedCornerShape(16.dp))
            .background(bg)
            .border(
                width = if (isSelected) 1.5.dp else 1.dp,
                brush = if (isSelected) Brush.horizontalGradient(GoldColors)
                else SolidColor(GoldDark.copy(alpha = 0.22f)),
                shape = RoundedCornerShape(16.dp)
            )
            .combinedClickable(
                onClick = onRowClick,
                onLongClick = onToggleSelect
            )
            .padding(horizontal = 14.dp, vertical = 12.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        // ---------- Left Icon or Media Thumbnail ----------
        Box(
            modifier = Modifier
                .size(48.dp)
                .clip(RoundedCornerShape(12.dp))
                .background(if (isSelected) Color(0xFF2B2109) else Color(0xFF161208))
                .border(
                    1.dp,
                    if (isSelected) GoldMain.copy(alpha = 0.7f) else GoldDark.copy(alpha = 0.28f),
                    RoundedCornerShape(12.dp)
                ),
            contentAlignment = Alignment.Center
        ) {
            if (thumb != null) {
                Image(
                    bitmap = thumb,
                    contentDescription = null,
                    contentScale = ContentScale.Crop,
                    modifier = Modifier.fillMaxSize()
                )
                if (entry.kind == EntryKind.VIDEO) {
                    Box(
                        modifier = Modifier
                            .size(22.dp)
                            .clip(CircleShape)
                            .background(Color.Black.copy(alpha = 0.65f))
                            .border(1.dp, GoldMain.copy(alpha = 0.8f), CircleShape),
                        contentAlignment = Alignment.Center
                    ) {
                        Canvas(modifier = Modifier.size(10.dp)) {
                            val p = Path().apply {
                                moveTo(size.width * 0.25f, size.height * 0.15f)
                                lineTo(size.width * 0.85f, size.height * 0.5f)
                                lineTo(size.width * 0.25f, size.height * 0.85f)
                                close()
                            }
                            drawPath(p, GoldMain)
                        }
                    }
                }
            } else {
                EntryVectorIcon(kind = entry.kind)
            }
        }

        Spacer(modifier = Modifier.width(14.dp))

        // ---------- Title & Metadata ----------
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = entry.name,
                color = if (isSelected) GoldLight else TextCream,
                fontSize = 15.sp,
                fontWeight = if (entry.isDir) FontWeight.Bold else FontWeight.Medium,
                maxLines = 2,
                overflow = TextOverflow.Ellipsis
            )

            Spacer(modifier = Modifier.height(3.dp))

            val subtitle = when {
                entry.isDir && folderStats != null ->
                    "${folderStats.fileCount} files  •  ${formatBytes(folderStats.totalBytes)}"
                entry.isDir && childCount != null ->
                    "$childCount item" + (if (childCount == 1) "" else "s") +
                        "  •  ${formatDate(entry.lastModified)}"
                entry.isDir ->
                    "Folder  •  ${formatDate(entry.lastModified)}"
                else -> {
                    val ext = entry.file.extension.uppercase(Locale.ROOT).takeIf { it.isNotEmpty() } ?: "FILE"
                    "$ext  •  ${formatBytes(entry.size)}  •  ${formatDate(entry.lastModified)}"
                }
            }
            Text(
                text = subtitle,
                color = if (isSelected) GoldMain else TextMuted,
                fontSize = 12.sp,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis
            )
        }

        Spacer(modifier = Modifier.width(10.dp))

        // ---------- Right Selection Circle (tappable on both folders and files) ----------
        Box(
            modifier = Modifier
                .size(36.dp)
                .clip(CircleShape)
                .clickable(onClick = onToggleSelect),
            contentAlignment = Alignment.Center
        ) {
            Canvas(modifier = Modifier.size(24.dp)) {
                val r = size.minDimension / 2f
                if (isSelected) {
                    drawCircle(
                        brush = Brush.linearGradient(GoldColors),
                        radius = r
                    )
                    val check = Path().apply {
                        moveTo(size.width * 0.28f, size.height * 0.52f)
                        lineTo(size.width * 0.44f, size.height * 0.68f)
                        lineTo(size.width * 0.74f, size.height * 0.34f)
                    }
                    drawPath(
                        path = check,
                        color = Color(0xFF0A0700),
                        style = Stroke(width = 2.4.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round)
                    )
                } else {
                    drawCircle(
                        color = GoldDark.copy(alpha = 0.55f),
                        radius = r - 1.dp.toPx(),
                        style = Stroke(width = 1.5.dp.toPx())
                    )
                }
            }
        }
    }
}

@Composable
private fun EntryVectorIcon(kind: EntryKind) {
    Canvas(modifier = Modifier.size(26.dp)) {
        val w = size.width
        val h = size.height
        val brush = Brush.linearGradient(GoldColors, Offset.Zero, Offset(w, h))
        val stroke = Stroke(width = 2.dp.toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round)

        when (kind) {
            EntryKind.FOLDER -> {
                val path = Path().apply {
                    moveTo(w * 0.08f, h * 0.26f)
                    lineTo(w * 0.38f, h * 0.26f)
                    lineTo(w * 0.48f, h * 0.38f)
                    lineTo(w * 0.92f, h * 0.38f)
                    lineTo(w * 0.92f, h * 0.82f)
                    lineTo(w * 0.08f, h * 0.82f)
                    close()
                }
                drawPath(path, GoldMain.copy(alpha = 0.18f))
                drawPath(path, brush, style = stroke)
            }
            EntryKind.VIDEO -> {
                drawRoundRect(
                    brush = brush,
                    topLeft = Offset(w * 0.1f, h * 0.18f),
                    size = Size(w * 0.8f, h * 0.64f),
                    cornerRadius = CornerRadius(4.dp.toPx()),
                    style = stroke
                )
                val play = Path().apply {
                    moveTo(w * 0.42f, h * 0.35f)
                    lineTo(w * 0.66f, h * 0.50f)
                    lineTo(w * 0.42f, h * 0.65f)
                    close()
                }
                drawPath(play, brush)
            }
            EntryKind.SUBTITLE -> {
                drawRoundRect(
                    brush = brush,
                    topLeft = Offset(w * 0.08f, h * 0.20f),
                    size = Size(w * 0.84f, h * 0.60f),
                    cornerRadius = CornerRadius(4.dp.toPx()),
                    style = stroke
                )
                drawLine(brush, Offset(w * 0.24f, h * 0.44f), Offset(w * 0.76f, h * 0.44f), stroke.width, StrokeCap.Round)
                drawLine(brush, Offset(w * 0.24f, h * 0.62f), Offset(w * 0.58f, h * 0.62f), stroke.width, StrokeCap.Round)
            }
            EntryKind.IMAGE -> {
                drawRoundRect(
                    brush = brush,
                    topLeft = Offset(w * 0.12f, h * 0.14f),
                    size = Size(w * 0.76f, h * 0.72f),
                    cornerRadius = CornerRadius(4.dp.toPx()),
                    style = stroke
                )
                drawCircle(brush, radius = w * 0.08f, center = Offset(w * 0.34f, h * 0.36f))
                val mtn = Path().apply {
                    moveTo(w * 0.18f, h * 0.76f)
                    lineTo(w * 0.44f, h * 0.50f)
                    lineTo(w * 0.60f, h * 0.66f)
                    lineTo(w * 0.74f, h * 0.54f)
                    lineTo(w * 0.84f, h * 0.76f)
                }
                drawPath(mtn, brush, style = stroke)
            }
            EntryKind.AUDIO -> {
                val bars = floatArrayOf(0.35f, 0.75f, 0.55f, 0.85f, 0.40f)
                for (i in bars.indices) {
                    val x = w * (0.18f + i * 0.16f)
                    val hh = h * bars[i] * 0.5f
                    drawLine(brush, Offset(x, h * 0.5f - hh), Offset(x, h * 0.5f + hh), stroke.width, StrokeCap.Round)
                }
            }
            EntryKind.ARCHIVE -> {
                drawRoundRect(
                    brush = brush,
                    topLeft = Offset(w * 0.16f, h * 0.12f),
                    size = Size(w * 0.68f, h * 0.76f),
                    cornerRadius = CornerRadius(4.dp.toPx()),
                    style = stroke
                )
                drawLine(brush, Offset(w * 0.5f, h * 0.22f), Offset(w * 0.5f, h * 0.62f), stroke.width, StrokeCap.Round)
                drawCircle(brush, radius = w * 0.08f, center = Offset(w * 0.5f, h * 0.70f))
            }
            EntryKind.FILE -> {
                val doc = Path().apply {
                    moveTo(w * 0.20f, h * 0.12f)
                    lineTo(w * 0.62f, h * 0.12f)
                    lineTo(w * 0.80f, h * 0.30f)
                    lineTo(w * 0.80f, h * 0.88f)
                    lineTo(w * 0.20f, h * 0.88f)
                    close()
                }
                drawPath(doc, brush, style = stroke)
                drawLine(brush, Offset(w * 0.34f, h * 0.48f), Offset(w * 0.66f, h * 0.48f), stroke.width, StrokeCap.Round)
                drawLine(brush, Offset(w * 0.34f, h * 0.66f), Offset(w * 0.56f, h * 0.66f), stroke.width, StrokeCap.Round)
            }
        }
    }
}

@Composable
private fun PermissionCard(onGrant: () -> Unit) {
    Box(
        modifier = Modifier
            .fillMaxSize()
            .padding(28.dp),
        contentAlignment = Alignment.Center
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .clip(RoundedCornerShape(24.dp))
                .background(CardSurface)
                .border(1.dp, Brush.linearGradient(GoldColors), RoundedCornerShape(24.dp))
                .padding(28.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            Text(
                text = "Full Storage Access",
                style = TextStyle(
                    brush = Brush.linearGradient(GoldColors),
                    fontSize = 22.sp,
                    fontWeight = FontWeight.Bold
                )
            )
            Text(
                text = "Grant All Files Access so QuickPush can browse folders directly and stream entire directory trees to your PC at full USB speed.",
                color = TextMuted,
                fontSize = 14.sp
            )
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(14.dp))
                    .background(Brush.horizontalGradient(GoldColors))
                    .clickable(onClick = onGrant)
                    .padding(vertical = 14.dp),
                contentAlignment = Alignment.Center
            ) {
                Text(
                    text = "ENABLE STORAGE ACCESS",
                    color = Color(0xFF0A0700),
                    fontSize = 14.sp,
                    fontWeight = FontWeight.ExtraBold,
                    letterSpacing = 1.sp
                )
            }
        }
    }
}
