package app.phonestats

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast

class MainActivity : Activity() {
    private lateinit var status: TextView
    private lateinit var prefs: Prefs

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(48, 72, 48, 48)
            setBackgroundColor(Color.WHITE)
        }
        fun text(t: String, size: Float = 15f, bold: Boolean = false) = TextView(this).apply {
            text = t; textSize = size; setTextColor(Color.rgb(20, 25, 35))
            if (bold) setTypeface(typeface, Typeface.BOLD)
            setPadding(0, 12, 0, 12)
        }.also { root.addView(it) }
        fun button(t: String, f: () -> Unit) = Button(this).apply { text = t; isAllCaps = false; setOnClickListener { f() } }.also { root.addView(it) }

        text("Мой телефон", 26f, true)
        text("Считает время в телефоне и места, где вы бываете, и раз в 15 минут отправляет на ваш сервер. Статистика — на вашем сайте.")
        text("Код подключения", 15f, true)
        val code = EditText(this).apply { hint = "вставьте код"; setText(prefs.code); isSingleLine = true }
        root.addView(code)
        button("Сохранить код") {
            prefs.code = code.text.toString().trim()
            Sync.schedule(this); Sync.now(this)
            Toast.makeText(this, "Сохранено", Toast.LENGTH_SHORT).show()
            refresh()
        }
        text("Разрешения", 15f, true)
        button("1. Доступ к статистике использования") {
            Toast.makeText(this, "Найдите «Мой телефон» и включите доступ", Toast.LENGTH_LONG).show()
            startActivity(Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS))
        }
        button("2. Местоположение — «Разрешить всегда»") { askLocation() }
        button("3. Работать в фоне без ограничений") {
            startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
        }
        button("Отправить сейчас") {
            Sync.now(this)
            Toast.makeText(this, "Отправляю…", Toast.LENGTH_SHORT).show()
        }
        status = text("")
        setContentView(ScrollView(this).apply { addView(root) })
        if (prefs.code.isNotBlank()) Sync.schedule(this)
    }

    override fun onResume() {
        super.onResume()
        refresh()
    }

    private fun askLocation() {
        if (!Perms.location(this)) {
            requestPermissions(arrayOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION), 1)
        } else if (!Perms.background(this)) {
            AlertDialog.Builder(this)
                .setMessage("Чтобы места записывались, когда приложение закрыто, на следующем экране выберите «Разрешить в любом режиме» / «Всегда».")
                .setPositiveButton("Понятно") { _, _ ->
                    requestPermissions(arrayOf(Manifest.permission.ACCESS_BACKGROUND_LOCATION), 2)
                }.show()
        } else {
            Toast.makeText(this, "Местоположение уже разрешено", Toast.LENGTH_SHORT).show()
        }
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == 1 && Perms.location(this) && Build.VERSION.SDK_INT >= 29 && !Perms.background(this)) askLocation()
        refresh()
    }

    private fun refresh() {
        fun mark(ok: Boolean) = if (ok) "✅" else "❌"
        status.text = listOf(
            "${mark(prefs.code.contains('#'))} код подключения",
            "${mark(Perms.usage(this))} статистика использования",
            "${mark(Perms.location(this))} местоположение",
            "${mark(Perms.background(this))} местоположение в фоне («всегда»)",
            "${mark(Perms.battery(this))} работа в фоне без ограничений",
            "",
            "Последняя отправка: ${prefs.lastSync}",
            "Ждут отправки точек: ${prefs.pending.length()}",
        ).joinToString("\n")
    }
}
