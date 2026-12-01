package com.quickpush.app

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.cos
import kotlin.math.max
import kotlin.math.min
import kotlin.math.sin
import kotlin.math.sqrt

val GoldLight = Color(0xFFFFF3B0)
val GoldMain = Color(0xFFFFD700)
val GoldDeep = Color(0xFFE6B422)
val GoldDark = Color(0xFFB8860B)
val GoldColors = listOf(GoldLight, GoldMain, GoldDeep, GoldDark)

private const val TAU = (2 * PI).toFloat()
private const val N = 48 // every shape is a polyline of N points, so any shape can morph into any other

/**
 * One drawable element: a round-capped, round-joined stroked polyline.
 * A dot is a zero-length line with a thick stroke, a ring is a circle-shaped polyline, a bar is a
 * thick line, etc. Because every element has the same representation, two loaders can be blended
 * element by element (points, thickness and alpha), which is what makes the transitions real morphs.
 */
private class Prim(
    val pts: FloatArray, val width: Float, val alpha: Float,
    val glow: Boolean = false, val closed: Boolean = false,
    val isArc: Boolean = false, val cx: Float = 0f, val cy: Float = 0f,
    val arcRad: Float = 0f, val arcMidDeg: Float = 0f, val arcSweepDeg: Float = 0f
)

private fun lerp(a: Float, b: Float, t: Float) = a + (b - a) * t

private fun wrap180(deg: Float): Float = ((deg % 360f) + 540f) % 360f - 180f

/** Collects the elements of one loader frame. */
private class Scene(val cx: Float, val cy: Float, val r: Float) {
    val items = ArrayList<Prim>()

    fun polar(rad: Float, ang: Float) = Offset(cx + rad * cos(ang), cy + rad * sin(ang))

    fun dot(at: Offset, rad: Float, alpha: Float = 1f, glow: Boolean = false) {
        val pts = FloatArray(2 * N)
        for (i in 0 until N) { pts[2 * i] = at.x; pts[2 * i + 1] = at.y }
        pts[2 * N - 2] += 0.01f
        items += Prim(pts, 2f * rad.coerceAtLeast(0.1f), alpha.coerceIn(0f, 1f), glow)
    }

    fun line(a: Offset, b: Offset, w: Float, alpha: Float = 1f) {
        val pts = FloatArray(2 * N)
        for (i in 0 until N) {
            val f = i / (N - 1f)
            pts[2 * i] = lerp(a.x, b.x, f); pts[2 * i + 1] = lerp(a.y, b.y, f)
        }
        items += Prim(pts, w, alpha.coerceIn(0f, 1f))
    }

    /** Arc (degrees, 0 = 3 o'clock, clockwise) around the scene centre; 360 gives a full ring. */
    fun arc(rad: Float, startDeg: Float, sweepDeg: Float, w: Float, alpha: Float = 1f) {
        val pts = FloatArray(2 * N)
        for (i in 0 until N) {
            val a = (startDeg + sweepDeg * i / (N - 1f)) * TAU / 360f
            pts[2 * i] = cx + rad * cos(a); pts[2 * i + 1] = cy + rad * sin(a)
        }
        items += Prim(
            pts, w, alpha.coerceIn(0f, 1f), closed = sweepDeg >= 359.9f,
            isArc = true, cx = cx, cy = cy,
            arcRad = rad, arcMidDeg = startDeg + sweepDeg * 0.5f, arcSweepDeg = sweepDeg
        )
    }

    /** Stroked rounded rectangle outline, rotated by [rotDeg]. */
    fun rrect(at: Offset, width: Float, height: Float, corner: Float, rotDeg: Float, w: Float, alpha: Float = 1f) {
        val hw = width / 2f; val hh = height / 2f
        val cr = corner.coerceIn(0f, min(hw, hh))
        val poly = ArrayList<Offset>()
        poly += Offset(hw, 0f)
        poly += Offset(hw, hh - cr)
        fun corner(ccx: Float, ccy: Float, from: Float) {
            for (k in 1..8) {
                val a = (from + 90f * k / 8f) * TAU / 360f
                poly += Offset(ccx + cr * cos(a), ccy + cr * sin(a))
            }
        }
        corner(hw - cr, hh - cr, 0f)
        poly += Offset(-hw + cr, hh)
        corner(-hw + cr, hh - cr, 90f)
        poly += Offset(-hw, -hh + cr)
        corner(-hw + cr, -hh + cr, 180f)
        poly += Offset(hw - cr, -hh)
        corner(hw - cr, -hh + cr, 270f)
        val res = resample(poly)
        val ra = rotDeg * TAU / 360f
        val c = cos(ra); val s = sin(ra)
        val pts = FloatArray(2 * N)
        for (i in 0 until N) {
            val x = res[2 * i]; val y = res[2 * i + 1]
            pts[2 * i] = at.x + x * c - y * s
            pts[2 * i + 1] = at.y + x * s + y * c
        }
        items += Prim(pts, w, alpha.coerceIn(0f, 1f), closed = true)
    }

    /** Filled rounded square, expressed as a thick stroke so that it morphs like everything else. */
    fun square(at: Offset, size: Float, alpha: Float = 1f) {
        val sw = size * 0.5f
        rrect(at, size - sw, size - sw, size * 0.05f, 0f, sw, alpha)
    }

    fun polyline(points: List<Offset>, w: Float, alpha: Float = 1f) {
        items += Prim(resample(points), w, alpha.coerceIn(0f, 1f))
    }
}

/** Resamples a polyline to exactly N points, evenly spaced by arc length. */
private fun resample(src: List<Offset>): FloatArray {
    val out = FloatArray(2 * N)
    val cum = FloatArray(src.size)
    for (i in 1 until src.size) {
        val dx = src[i].x - src[i - 1].x; val dy = src[i].y - src[i - 1].y
        cum[i] = cum[i - 1] + sqrt(dx * dx + dy * dy)
    }
    val total = cum.last()
    var seg = 1
    for (k in 0 until N) {
        val target = total * k / (N - 1f)
        while (seg < src.size - 1 && cum[seg] < target) seg++
        val a = src[seg - 1]; val b = src[seg]
        val len = cum[seg] - cum[seg - 1]
        val f = if (len <= 1e-6f) 0f else ((target - cum[seg - 1]) / len).coerceIn(0f, 1f)
        out[2 * k] = lerp(a.x, b.x, f); out[2 * k + 1] = lerp(a.y, b.y, f)
    }
    return out
}

private fun wave(p: Float, shift: Float) = 0.5f + 0.5f * sin(TAU * (p - shift))

// ---------- 21 animations; p is a seamless loop in [0,1) ----------
private fun Scene.a1(p: Float) {
    val sw = r * 0.16f
    arc(r, 0f, 360f, sw, 0.12f)
    arc(r, p * 720f, 110f + 80f * sin(p * TAU), sw)
}

private fun Scene.a2(p: Float) {
    for (i in 0 until 8) {
        val f = (i + 1) / 8f
        dot(polar(r, p * TAU + i * TAU / 8), r * 0.13f * (0.4f + 0.6f * f), f)
    }
}

private fun Scene.a3(p: Float) {
    val sw = r * 0.14f
    val s1 = 120f + 55f * sin(p * TAU)
    val s2 = 120f - 55f * sin(p * TAU)
    arc(r * 0.92f, p * 720f, s1, sw)
    arc(r * 0.52f, p * 720f + 180f + 35f * sin(p * TAU), s2, sw * 0.9f, 0.9f)
}

private fun Scene.a4(p: Float) {
    val w = r * 0.26f; val g = r * 0.12f
    val total = 5 * w + 4 * g
    for (i in 0 until 5) {
        val h = r * (0.35f + 0.95f * wave(p, i / 5f))
        val x = cx - total / 2 + i * (w + g) + w / 2
        val half = max(h - w, 0f) / 2
        line(Offset(x, cy - half), Offset(x, cy + half), w)
    }
}

private fun Scene.a5(p: Float) {
    for (i in 0 until 5) {
        val y = cy - r * 0.35f * sin(TAU * (p - i / 5f))
        dot(Offset(cx + (i - 2) * r * 0.42f, y), r * 0.12f)
    }
}

private fun Scene.a6(p: Float) {
    val s = r * (1.1f + 0.15f * sin(p * TAU))
    rrect(Offset(cx, cy), s, s, s * 0.28f, p * 360f, r * 0.1f)
    val s2 = s * 0.55f
    rrect(Offset(cx, cy), s2, s2, s2 * 0.28f, -p * 360f, r * 0.08f, 0.7f)
}

private fun Scene.a7(p: Float) {
    val sw = r * 0.15f
    val sweep = 85f + 45f * sin(p * TAU)
    arc(r * 0.92f, p * 720f, sweep, sw)
    arc(r * 0.92f, p * 720f + 180f, sweep, sw, 0.85f)
}

private fun Scene.a8(p: Float) {
    for (i in 0 until 14) {
        val t = i / 14f
        dot(polar(r * (0.12f + 0.88f * t), p * TAU + t * TAU * 1.5f), r * 0.1f * (0.4f + t), 0.25f + 0.75f * t)
    }
}

private fun Scene.a9(p: Float) {
    val s = 0.5f + 0.5f * sin(p * TAU)
    val rad = r * (0.4f + 0.5f * s)
    dot(Offset(cx, cy), rad, 1f, glow = true)
    arc(r, 0f, 360f, r * 0.04f, 0.2f)
}

private fun Scene.a10(p: Float) {
    dot(Offset(cx, cy), r * 0.1f)
    for (k in 1..3) {
        val rr = r * (0.3f + 0.28f * (k - 1))
        arc(rr, 0f, 360f, r * 0.02f, 0.15f)
        dot(polar(rr, p * TAU * (4 - k) + k), r * 0.09f)
    }
}

private fun Scene.a11(p: Float) {
    for (ix in 0 until 3) for (iy in 0 until 3) {
        val s = wave(p, (ix + iy) / 5f)
        val sq = r * 0.4f * (0.4f + 0.6f * s)
        square(Offset(cx + (ix - 1) * r * 0.65f, cy + (iy - 1) * r * 0.65f), sq, 0.3f + 0.7f * s)
    }
}

private fun Scene.a12(p: Float) {
    arc(r, 0f, 360f, r * 0.04f, 0.15f)
    for (k in 0 until 40) {
        val f = k / 40f
        line(Offset(cx, cy), polar(r, p * TAU - f * 1.3f), r * 0.05f, (1f - f) * 0.9f)
    }
}

private fun Scene.a13(p: Float) {
    val rad = r * (0.55f + 0.25f * sin(p * TAU * 2))
    for (i in 0 until 3) dot(polar(rad, p * TAU + i * TAU / 3), r * 0.16f)
}

private fun Scene.a14(p: Float) {
    for (layer in 0 until 2) {
        val steps = 48
        val pts = ArrayList<Offset>()
        for (i in 0..steps) {
            val u = i / steps.toFloat()
            val x = cx - r + 2 * r * u
            val env = sin(u * PI.toFloat())
            val y = cy + r * 0.45f * env * sin(u * TAU * 1.5f + p * TAU * (1 + layer) * (if (layer == 0) 1 else -1))
            pts += Offset(x, y)
        }
        polyline(pts, r * 0.08f, if (layer == 0) 1f else 0.4f)
    }
}

private fun Scene.a15(p: Float) {
    for (i in 0 until 8) {
        val s = wave(p, i / 8f)
        dot(polar(r * 0.62f, i * TAU / 8), r * 0.2f * (0.35f + 0.65f * s), 0.3f + 0.7f * s)
    }
    dot(Offset(cx, cy), r * 0.08f)
}

private fun Scene.a16(p: Float) {
    for (i in 0 until 12) {
        val ang = i * TAU / 12 - TAU / 4
        val q = (((i / 12f - p) % 1f) + 1f) % 1f
        line(polar(r * 0.6f, ang), polar(r, ang), r * 0.11f, 0.12f + 0.88f * (1f - q))
    }
}

private fun Scene.a17(p: Float) {
    for (k in 0 until 26) {
        val f = k / 26f
        val t = (p - k * 0.012f) * TAU
        dot(Offset(cx + r * sin(t), cy + r * 0.5f * sin(2 * t)), r * 0.12f * (1f - f * 0.7f), 1f - f)
    }
}

private fun Scene.a18(p: Float) {
    for (i in 0 until 3) {
        val q = (p + i / 3f) % 1f
        val s = r * 1.4f * q
        rrect(Offset(cx, cy), s, s, s * 0.15f, 45f, r * 0.07f, 1f - q)
    }
}

private fun Scene.a19(p: Float) {
    for (i in 0 until 12) {
        val s = wave(p, i / 12f)
        dot(polar(r * 0.8f, i * TAU / 12), r * 0.16f * (0.3f + 0.7f * s), 0.4f + 0.6f * s)
    }
    arc(r * 0.4f, p * 360f, 60f, r * 0.08f, 0.6f)
}

private fun Scene.a20(p: Float) {
    dot(Offset(cx, cy), r * 0.11f, glow = true)
    for (k in 0 until 3) {
        val rr = r * (0.34f + 0.28f * k)
        val wv = wave(p, k / 3f)
        val sweep = 135f + 65f * wv
        val startDeg = p * 360f + k * 120f + 25f * sin(TAU * (p - k / 3f))
        arc(rr, startDeg, sweep, r * 0.09f, 0.7f + 0.3f * wv)
        val headAng = (startDeg + sweep) * TAU / 360f
        dot(polar(rr, headAng), r * (0.09f + 0.03f * wv))
    }
}

private fun Scene.a21(p: Float) {
    val core = wave(p, 0f)
    dot(Offset(cx, cy), r * (0.10f + 0.05f * core), glow = true)
    for (k in 0 until 3) {
        val wv = wave(p, k / 3f)
        val rr = r * (0.30f + 0.28f * k + 0.05f * sin(TAU * (p - k / 3f)))
        arc(rr, 0f, 360f, r * (0.035f + 0.055f * wv), 0.35f + 0.65f * wv)
        val ang = p * TAU + k * TAU / 3f
        val dr = r * (0.34f + 0.50f * wave(p, (k + 0.5f) / 3f))
        dot(polar(dr, ang), r * (0.08f + 0.03f * wv))
    }
}


// Ordered so that neighbouring loaders look alike (rings, orbiting dots, bars/lines, squares),
// which gives the morph between them the least work to do.
private val Loaders: List<Scene.(Float) -> Unit> = listOf(
    { p -> a1(p) }, { p -> a7(p) }, { p -> a3(p) }, { p -> a13(p) },
    { p -> a2(p) }, { p -> a8(p) }, { p -> a17(p) }, { p -> a5(p) },
    { p -> a4(p) }, { p -> a14(p) }, { p -> a16(p) }, { p -> a12(p) }, { p -> a15(p) },
    { p -> a19(p) }, { p -> a20(p) }, { p -> a21(p) }, { p -> a10(p) },
    { p -> a9(p) }, { p -> a11(p) }, { p -> a6(p) }, { p -> a18(p) },
)

private fun smooth(x: Float): Float { val c = x.coerceIn(0f, 1f); return c * c * (3f - 2f * c) }

private const val DELAY = 0.35f

/** How element [ia] of loader A is paired with element [ib] of loader B, and how their points line up. */
private class Link(
    val ia: Int, val ib: Int, val aReal: Boolean, val bReal: Boolean,
    val closed: Boolean, val rev: Boolean, val shift: Int, val delay: Float
)

private fun centroid(p: Prim): Offset {
    var sx = 0f; var sy = 0f
    for (i in 0 until N) { sx += p.pts[2 * i]; sy += p.pts[2 * i + 1] }
    return Offset(sx / N, sy / N)
}

private fun spread(p: Prim, c: Offset): Float {
    var s = 0f
    for (i in 0 until N) {
        val dx = p.pts[2 * i] - c.x; val dy = p.pts[2 * i + 1] - c.y
        s += sqrt(dx * dx + dy * dy)
    }
    return s / N
}

private fun dist(a: Offset, b: Offset): Float {
    val dx = a.x - b.x; val dy = a.y - b.y
    return sqrt(dx * dx + dy * dy)
}

/** Index of the point in B that corresponds to point [k] of A. */
private fun mapIdx(l: Link, k: Int): Int {
    if (l.closed) {
        val m = N - 1
        return if (!l.rev) (k + l.shift) % m else (((l.shift - k) % m) + m) % m
    }
    return if (l.rev) N - 1 - k else k
}

/**
 * Decides which element of A turns into which element of B: nearest/most similar first (position,
 * size, thickness). Leftover elements split off from, or merge into, their most similar partner.
 * Closed shapes are also rotated/flipped so their points line up with the least movement.
 */
private fun computePairs(a: Scene, b: Scene): List<Link> {
    val na = a.items.size; val nb = b.items.size
    val ca = a.items.map { centroid(it) }; val cb = b.items.map { centroid(it) }
    val sa = a.items.mapIndexed { i, it -> spread(it, ca[i]) }
    val sb = b.items.mapIndexed { i, it -> spread(it, cb[i]) }
    fun cost(i: Int, j: Int): Float {
        val pa = a.items[i]; val pb = b.items[j]
        if (pa.isArc && pb.isArc) {
            val dr = abs(pa.arcRad - pb.arcRad)
            val dw = abs(pa.width - pb.width)
            val dc = if (pa.closed != pb.closed) a.r * 0.35f else 0f
            val da = if (!pa.closed && !pb.closed) abs(wrap180(pa.arcMidDeg - pb.arcMidDeg)) / 180f * a.r * 0.25f else 0f
            return dr + 0.5f * dw + dc + da
        }
        val typePenalty = if (pa.isArc != pb.isArc) a.r * 2f else 0f
        val dw = abs(pa.width - pb.width); val ds = abs(sa[i] - sb[j])
        return typePenalty + dist(ca[i], cb[j]) + 0.6f * ds + 0.5f * dw
    }
    val edges = ArrayList<Triple<Float, Int, Int>>()
    for (i in 0 until na) for (j in 0 until nb) edges += Triple(cost(i, j), i, j)
    edges.sortBy { it.first }

    val usedA = BooleanArray(na); val usedB = BooleanArray(nb)
    val pairs = ArrayList<IntArray>() // ia, ib, aReal, bReal
    var left = min(na, nb)
    for (e in edges) {
        if (left == 0) break
        if (usedA[e.second] || usedB[e.third]) continue
        usedA[e.second] = true; usedB[e.third] = true; left--
        pairs += intArrayOf(e.second, e.third, 1, 1)
    }
    for (i in 0 until na) if (!usedA[i]) {
        val j = (0 until nb).minByOrNull { cost(i, it) }!!
        pairs += intArrayOf(i, j, 1, 0)
    }
    for (j in 0 until nb) if (!usedB[j]) {
        val i = (0 until na).minByOrNull { cost(it, j) }!!
        pairs += intArrayOf(i, j, 0, 1)
    }

    val r = a.r
    return pairs.map { pr ->
        val pa = a.items[pr[0]]; val pb = b.items[pr[1]]
        val closed = pa.closed && pb.closed
        var bestRev = false; var bestShift = 0; var best = Float.MAX_VALUE
        for (rev in booleanArrayOf(false, true)) {
            val shifts = if (closed) N - 1 else 1
            for (s in 0 until shifts) {
                val probe = Link(0, 0, true, true, closed, rev, s, 0f)
                var sum = 0f
                for (k in 0 until N) {
                    val j = mapIdx(probe, k)
                    val dx = pa.pts[2 * k] - pb.pts[2 * j]; val dy = pa.pts[2 * k + 1] - pb.pts[2 * j + 1]
                    sum += dx * dx + dy * dy
                }
                if (sum < best - 1e-3f) { best = sum; bestRev = rev; bestShift = s }
            }
        }
        val da = (if (pa.isArc) pa.arcRad / r else dist(ca[pr[0]], Offset(a.cx, a.cy)) / r).coerceIn(0f, 1f)
        val db = (if (pb.isArc) pb.arcRad / r else dist(cb[pr[1]], Offset(a.cx, a.cy)) / r).coerceIn(0f, 1f)
        Link(pr[0], pr[1], pr[2] == 1, pr[3] == 1, closed, bestRev, bestShift, DELAY * (da + db) / 2f)
    }
}

/**
 * Blends scene [a] into scene [b] at progress [x] (0..1) using the precomputed [links]. Elements
 * further from the centre start slightly later, so the change ripples outward as one motion.
 */
private fun morph(a: Scene, b: Scene, x: Float, links: List<Link>): List<Prim> {
    val out = ArrayList<Prim>(links.size)
    for (l in links) {
        val pa = a.items[l.ia]; val pb = b.items[l.ib]
        val t = smooth((x - l.delay) / (1f - DELAY))
        val pts = FloatArray(2 * N)
        if (pa.isArc && pb.isArc) {
            val rad = lerp(pa.arcRad, pb.arcRad, t)
            val sweep = lerp(pa.arcSweepDeg, pb.arcSweepDeg, t)
            val midDeg = when {
                pa.closed && pb.closed -> 0f
                pa.closed -> pb.arcMidDeg
                pb.closed -> pa.arcMidDeg
                else -> pa.arcMidDeg + wrap180(pb.arcMidDeg - pa.arcMidDeg) * t
            }
            val startDeg = midDeg - sweep * 0.5f
            val cx = lerp(pa.cx, pb.cx, t); val cy = lerp(pa.cy, pb.cy, t)
            for (k in 0 until N) {
                val ang = (startDeg + sweep * k / (N - 1f)) * TAU / 360f
                pts[2 * k] = cx + rad * cos(ang)
                pts[2 * k + 1] = cy + rad * sin(ang)
            }
        } else {
            for (k in 0 until N) {
                val j = mapIdx(l, k)
                pts[2 * k] = lerp(pa.pts[2 * k], pb.pts[2 * j], t)
                pts[2 * k + 1] = lerp(pa.pts[2 * k + 1], pb.pts[2 * j + 1], t)
            }
        }
        val alphaA = if (l.aReal) pa.alpha else 0f
        val alphaB = if (l.bReal) pb.alpha else 0f
        out += Prim(pts, lerp(pa.width, pb.width, t), lerp(alphaA, alphaB, t), if (t < 0.5f) pa.glow else pb.glow)
    }
    return out
}

/**
 * Cycles through all loaders; each is shown ~4s, then literally morphs into the next one
 * (shape by shape) rather than fading out and in.
 */
@Composable
fun CyclingLoader(modifier: Modifier = Modifier) {
    var t by remember { mutableFloatStateOf(0f) }
    LaunchedEffect(Unit) {
        val start = withFrameNanos { it }
        while (true) withFrameNanos { t = (it - start) / 1_000_000_000f }
    }
    val cycle = 4.5f
    val trans = 1.8f
    val idx = (t / cycle).toInt()
    val local = t - idx * cycle
    val x = ((local - (cycle - trans)) / trans).coerceIn(0f, 1f)
    val intro = (t / 0.6f).coerceIn(0f, 1f)
    val p = (t % 2f) / 2f
    val cur = idx % Loaders.size
    val next = (idx + 1) % Loaders.size
    val linkCache = remember(idx) { arrayOfNulls<List<Link>>(1) }

    Canvas(modifier.fillMaxSize()) {
        val r = size.minDimension / 2f * 0.8f
        val a = Scene(center.x, center.y, r).also { Loaders[cur](it, p) }
        val prims: List<Prim> = if (x <= 0f) a.items else {
            val b = Scene(center.x, center.y, r).also { Loaders[next](it, p) }
            val links = linkCache[0] ?: computePairs(a, b).also { linkCache[0] = it }
            morph(a, b, x, links)
        }
        val linear = Brush.linearGradient(GoldColors, Offset.Zero, Offset(size.width, size.height))
        val path = Path()
        for (pr in prims) {
            path.rewind()
            path.moveTo(pr.pts[0], pr.pts[1])
            for (i in 1 until N) path.lineTo(pr.pts[2 * i], pr.pts[2 * i + 1])
            val brush = if (pr.glow) {
                val rad = (pr.width / 2f).coerceAtLeast(0.5f)
                Brush.radialGradient(listOf(GoldLight, GoldMain, GoldDark), Offset(pr.pts[0], pr.pts[1]), rad)
            } else linear
            drawPath(
                path, brush, alpha = (pr.alpha * intro).coerceIn(0f, 1f),
                style = Stroke(pr.width, cap = StrokeCap.Round, join = StrokeJoin.Round)
            )
        }
    }
}
