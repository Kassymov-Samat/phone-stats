package app.phonestats

import android.Manifest
import android.app.AppOpsManager
import android.app.usage.UsageEvents
import android.app.usage.UsageStatsManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.Bundle
import android.os.Looper
import android.os.PowerManager
import android.os.Process
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Настройки: код подключения «адрес#токен», что уже отправлено, очередь точек без сети. */
class Prefs(c: Context) {
    private val sp = c.getSharedPreferences("s", Context.MODE_PRIVATE)
    var code: String
        get() = sp.getString("code", "") ?: ""
        set(v) = sp.edit().putString("code", v).apply()
    var lastUsageTs: Long
        get() = sp.getLong("lastUsageTs", 0)
        set(v) = sp.edit().putLong("lastUsageTs", v).apply()
    var lastSync: String
        get() = sp.getString("lastSync", "ещё не было") ?: ""
        set(v) = sp.edit().putString("lastSync", v).apply()
    var pending: JSONArray
        get() = try { JSONArray(sp.getString("pending", "[]")) } catch (e: Exception) { JSONArray() }
        set(v) = sp.edit().putString("pending", v.toString()).apply()

    fun addPending(p: JSONObject) {
        val a = pending
        a.put(p)
        val out = JSONArray()
        val start = maxOf(0, a.length() - 5000)
        for (i in start until a.length()) out.put(a.get(i))
        pending = out
    }

    fun dropPending(n: Int) {
        val a = pending
        val out = JSONArray()
        for (i in n until a.length()) out.put(a.get(i))
        pending = out
    }
}

object Perms {
    fun usage(c: Context): Boolean {
        val ops = c.getSystemService(AppOpsManager::class.java)
        val mode = if (Build.VERSION.SDK_INT >= 29)
            ops.unsafeCheckOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, Process.myUid(), c.packageName)
        else @Suppress("DEPRECATION") ops.checkOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, Process.myUid(), c.packageName)
        return mode == AppOpsManager.MODE_ALLOWED
    }

    fun location(c: Context) = c.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED ||
            c.checkSelfPermission(Manifest.permission.ACCESS_COARSE_LOCATION) == PackageManager.PERMISSION_GRANTED

    fun background(c: Context) = Build.VERSION.SDK_INT < 29 ||
            c.checkSelfPermission(Manifest.permission.ACCESS_BACKGROUND_LOCATION) == PackageManager.PERMISSION_GRANTED

    fun battery(c: Context) = c.getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(c.packageName)
}

object Sync {
    fun schedule(c: Context) {
        val req = PeriodicWorkRequestBuilder<SyncWorker>(15, TimeUnit.MINUTES).build()
        WorkManager.getInstance(c).enqueueUniquePeriodicWork("sync", ExistingPeriodicWorkPolicy.UPDATE, req)
    }

    fun now(c: Context) {
        WorkManager.getInstance(c).enqueueUniqueWork("now", ExistingWorkPolicy.REPLACE, OneTimeWorkRequestBuilder<SyncWorker>().build())
    }
}

/** Время в приложениях: сеансы «приложение на экране» из системной статистики использования. */
object Usage {
    private val skip = setOf("com.android.systemui", "android")

    fun collect(c: Context, from: Long, to: Long): Pair<JSONArray, JSONArray> {
        val usm = c.getSystemService(UsageStatsManager::class.java)
        val pm = c.packageManager
        val home = pm.queryIntentActivities(Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME), 0)
            .map { it.activityInfo.packageName }.toSet()
        val labels = HashMap<String, String>()
        fun label(p: String) = labels.getOrPut(p) {
            try { pm.getApplicationLabel(pm.getApplicationInfo(p, 0)).toString() } catch (e: Exception) { p }
        }
        val sessions = JSONArray()
        val unlocks = JSONArray()
        var cur: String? = null
        var curStart = 0L
        fun close(t: Long) {
            val p = cur ?: return
            if (t - curStart >= 1000 && p !in home && p !in skip)
                sessions.put(JSONObject().put("p", p).put("l", label(p)).put("s", curStart).put("e", t))
            cur = null
        }
        val ev = usm.queryEvents(from, to)
        val e = UsageEvents.Event()
        while (ev.hasNextEvent()) {
            ev.getNextEvent(e)
            val t = e.timeStamp
            when (e.eventType) {
                1 -> if (cur != e.packageName) { close(t); cur = e.packageName; curStart = t }   // на экране
                2 -> if (cur == e.packageName) close(t)                                         // ушло с экрана
                16, 17 -> close(t)                                                               // экран погас / заблокирован
                18 -> unlocks.put(t)                                                             // разблокировка
            }
        }
        if (cur != null && c.getSystemService(PowerManager::class.java).isInteractive) close(to)
        return sessions to unlocks
    }
}

/** Одна точка местоположения: свежая, а если не получилось за 30 с — последняя известная (не старше 20 мин). */
object Where {
    fun capture(c: Context): JSONObject? {
        if (!Perms.location(c)) return null
        val lm = c.getSystemService(LocationManager::class.java)
        val providers = ArrayList<String>()
        if (Build.VERSION.SDK_INT >= 31 && lm.hasProvider(LocationManager.FUSED_PROVIDER)) providers.add(LocationManager.FUSED_PROVIDER)
        for (p in listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER))
            if (try { lm.isProviderEnabled(p) } catch (e: Exception) { false }) providers.add(p)
        var loc: Location? = null
        try {
            for (p in providers) {
                loc = current(c, lm, p)
                if (loc != null) break
            }
            if (loc == null) {
                loc = providers.mapNotNull { lm.getLastKnownLocation(it) }.maxByOrNull { it.time }
                if (loc != null && System.currentTimeMillis() - loc.time > 20 * 60_000) loc = null
            }
        } catch (e: SecurityException) {
            return null
        }
        val l = loc ?: return null
        return JSONObject().put("t", System.currentTimeMillis()).put("lat", l.latitude).put("lon", l.longitude)
            .put("acc", if (l.hasAccuracy()) l.accuracy.toDouble() else -1.0)
    }

    @Suppress("MissingPermission", "DEPRECATION")
    private fun current(c: Context, lm: LocationManager, provider: String): Location? {
        val latch = CountDownLatch(1)
        var got: Location? = null
        if (Build.VERSION.SDK_INT >= 30) {
            lm.getCurrentLocation(provider, null, c.mainExecutor) { l -> got = l; latch.countDown() }
            latch.await(30, TimeUnit.SECONDS)
        } else {
            val listener = object : LocationListener {
                override fun onLocationChanged(l: Location) { got = l; latch.countDown() }
                override fun onStatusChanged(p: String?, s: Int, b: Bundle?) {}
                override fun onProviderEnabled(p: String) {}
                override fun onProviderDisabled(p: String) {}
            }
            lm.requestSingleUpdate(provider, listener, Looper.getMainLooper())
            latch.await(30, TimeUnit.SECONDS)
            lm.removeUpdates(listener)
        }
        return got
    }
}

class SyncWorker(c: Context, p: WorkerParameters) : Worker(c, p) {
    override fun doWork(): Result {
        val c = applicationContext
        val prefs = Prefs(c)
        Where.capture(c)?.let { prefs.addPending(it) }
        val code = prefs.code
        val cut = code.lastIndexOf('#')
        if (cut < 0) return Result.success()
        val url = code.substring(0, cut).trim()
        val token = code.substring(cut + 1).trim()

        val now = System.currentTimeMillis()
        val from = maxOf(prefs.lastUsageTs - 2 * 3600_000L, now - 7 * 86400_000L)
        val (sessions, unlocks) = if (Perms.usage(c)) Usage.collect(c, from, now) else JSONArray() to JSONArray()
        val pending = prefs.pending
        val body = JSONObject()
            .put("device", "${Build.MANUFACTURER} ${Build.MODEL}")
            .put("tz", TimeZone.getDefault().id)
            .put("from", from).put("to", now)
            .put("usage_ok", Perms.usage(c))
            .put("sessions", sessions).put("unlocks", unlocks).put("locations", pending)
        val stamp = SimpleDateFormat("dd.MM HH:mm", Locale("ru")).format(Date())
        return try {
            val conn = URL(url).openConnection() as HttpURLConnection
            conn.requestMethod = "POST"
            conn.connectTimeout = 20_000
            conn.readTimeout = 60_000
            conn.doOutput = true
            conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
            conn.setRequestProperty("X-Token", token)
            conn.outputStream.use { it.write(body.toString().toByteArray()) }
            val code2 = conn.responseCode
            conn.disconnect()
            if (code2 == 200) {
                prefs.lastUsageTs = now
                prefs.dropPending(pending.length())
                prefs.lastSync = "$stamp — отправлено (приложений: ${sessions.length()}, точек: ${pending.length()})"
            } else {
                prefs.lastSync = "$stamp — сервер ответил $code2" + if (code2 == 403) " (неверный код подключения)" else ""
            }
            Result.success()
        } catch (e: Exception) {
            prefs.lastSync = "$stamp — нет связи с сервером, отправлю позже"
            Result.success()
        }
    }
}
