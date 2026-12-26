package ru.evgenykon.piheadset;

import android.Manifest;
import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.telephony.PhoneStateListener;
import android.telephony.TelephonyManager;
import android.view.View;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.ListView;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;
import org.json.JSONTokener;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Пульт к Pi-рекордеру: кнопка записи, набор номера, список записей,
 * автозапись по началу звонка. Сам звук пишется на Raspberry Pi.
 */
public class MainActivity extends Activity {

    interface Callback {
        void done(JSONObject o, String err);
    }

    private static final String PREFS = "piheadset";
    private static final int REQ_PERMS = 1;

    private EditText urlEdit, numberEdit;
    private String callNumber = "";   // номер текущего звонка (для имени файла записи)
    private TextView statusText;
    private TextView btText;
    private TextView bigState;
    private Button refreshBtn;
    private android.widget.SeekBar farVol, nearVol, farRecVol, nearRecVol;
    private TextView farVolLabel, nearVolLabel, farRecLabel, nearRecLabel;
    private android.widget.ProgressBar farRecMeter, nearRecMeter;
    private Button fHighpass, fNoise, fLevel;
    private TextView diskText;
    private android.view.View urlRow;
    private ListView list;

    private ArrayAdapter<String> adapter;
    private final ArrayList<String> names = new ArrayList<>();
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService io = Executors.newSingleThreadExecutor();

    private boolean recording;
    private boolean btPowered = true;
    private boolean phoneConnected;
    private double lastDur;
    private String lastFile = "";
    private boolean autoBusy;
    private boolean resumed;
    private SharedPreferences prefs;
    private PhoneStateListener phoneListener;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        urlEdit = findViewById(R.id.urlEdit);
        numberEdit = findViewById(R.id.numberEdit);
        statusText = findViewById(R.id.statusText);
        btText = findViewById(R.id.btText);
        bigState = findViewById(R.id.bigState);
        refreshBtn = findViewById(R.id.refreshBtn);
        farVol = findViewById(R.id.farVol);
        nearVol = findViewById(R.id.nearVol);
        farVolLabel = findViewById(R.id.farVolLabel);
        nearVolLabel = findViewById(R.id.nearVolLabel);
        farRecVol = findViewById(R.id.farRecVol);
        nearRecVol = findViewById(R.id.nearRecVol);
        farRecLabel = findViewById(R.id.farRecLabel);
        nearRecLabel = findViewById(R.id.nearRecLabel);
        farRecMeter = findViewById(R.id.farRecMeter);
        nearRecMeter = findViewById(R.id.nearRecMeter);
        fHighpass = findViewById(R.id.fHighpass);
        fNoise = findViewById(R.id.fNoise);
        fLevel = findViewById(R.id.fLevel);
        diskText = findViewById(R.id.diskText);
        urlRow = findViewById(R.id.urlRow);
        setupAudioUi();
        list = findViewById(R.id.list);

        adapter = new ArrayAdapter<>(this, android.R.layout.simple_list_item_1, new ArrayList<>());
        list.setAdapter(adapter);

        urlEdit.setText(prefs.getString("url", ""));
        // если адрес уже сохранён — поле ввода не показываем (тап по строке «сервер …» вернёт его)
        urlRow.setVisibility(prefs.getString("url", "").isEmpty() ? android.view.View.VISIBLE : android.view.View.GONE);
        statusText.setOnClickListener(v -> urlRow.setVisibility(
                urlRow.getVisibility() == android.view.View.GONE ? android.view.View.VISIBLE : android.view.View.GONE));
        // адрес сохраняется на лету, даже если не нажимать OK
        urlEdit.addTextChangedListener(new android.text.TextWatcher() {
            @Override public void beforeTextChanged(CharSequence s, int st, int c, int a) { }
            @Override public void onTextChanged(CharSequence s, int st, int b, int c) { }
            @Override public void afterTextChanged(android.text.Editable s) {
                prefs.edit().putString("url", base()).apply();
            }
        });

        findViewById(R.id.saveBtn).setOnClickListener(v -> saveUrl());
        findViewById(R.id.btBtn).setOnClickListener(v -> showBtDialog());
        refreshBtn.setOnClickListener(v -> { refresh(); refreshBt(); loadList(); });
        findViewById(R.id.listRefreshBtn).setOnClickListener(v -> loadList());
        findViewById(R.id.splitBtn).setOnClickListener(v -> confirmSplit());
        findViewById(R.id.callBtn).setOnClickListener(v -> dial());
        list.setOnItemClickListener((p, v, pos, id) -> {
            if (pos < names.size()) {
                Intent i = new Intent(Intent.ACTION_VIEW,
                        Uri.parse(base() + "/recordings/" + Uri.encode(names.get(pos))));
                startActivity(i);
            }
        });
        list.setOnItemLongClickListener((p, v, pos, id) -> {
            if (pos < names.size()) fileMenu(names.get(pos));
            return true;
        });

        requestPermissionsIfNeeded();
        setupCallWatch();
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        refresh();
        loadList();
        pollLoop();
        levelsLoop();
    }

    private void levelsLoop() {
        if (!resumed) return;
        call("/levels", "GET", (o, err) -> {
            if (o != null) {
                farRecMeter.setProgress((int) Math.round(Math.min(1.0, o.optDouble("far", 0)) * 100));
                nearRecMeter.setProgress((int) Math.round(Math.min(1.0, o.optDouble("near", 0)) * 100));
            }
        });
        ui.postDelayed(this::levelsLoop, 400);
    }

    @Override
    protected void onPause() {
        super.onPause();
        prefs.edit().putString("url", base()).apply();
        resumed = false;
        ui.removeCallbacksAndMessages(null);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        io.shutdownNow();
        if (phoneListener != null) {
            TelephonyManager tm = (TelephonyManager) getSystemService(TELEPHONY_SERVICE);
            if (tm != null) tm.listen(phoneListener, PhoneStateListener.LISTEN_NONE);
        }
    }

    // ------------------------------------------------------------------ net

    private String base() {
        String s = urlEdit.getText().toString().trim();
        if (s.isEmpty()) return "";
        if (!s.startsWith("http://") && !s.startsWith("https://")) s = "http://" + s;
        while (s.endsWith("/")) s = s.substring(0, s.length() - 1);
        return s;
    }

    private void saveUrl() {
        prefs.edit().putString("url", base()).apply();
        if (!base().isEmpty()) urlRow.setVisibility(android.view.View.GONE);
        refresh();
        loadList();
    }

    /** HTTP-запрос к recorderd; колбэк вызывается в UI-потоке. */
    private void call(String path, String method, Callback cb) {
        final String b = base();
        if (b.isEmpty()) {
            cb.done(null, getString(R.string.hint_url));
            return;
        }
        io.execute(() -> {
            HttpURLConnection c = null;
            try {
                c = (HttpURLConnection) new URL(b + path).openConnection();
                c.setRequestMethod(method);
                c.setConnectTimeout(3000);
                c.setReadTimeout(15000);
                if (!"GET".equals(method)) {
                    c.setDoOutput(true);
                    try (OutputStream os = c.getOutputStream()) {
                        // пустое тело
                    }
                }
                int code = c.getResponseCode();
                InputStream is = code < 400 ? c.getInputStream() : c.getErrorStream();
                String body = is == null ? "{}" : new String(readAll(is), StandardCharsets.UTF_8);
                Object parsed = new JSONTokener(body).nextValue();
                JSONObject o;
                if (parsed instanceof JSONObject) {
                    o = (JSONObject) parsed;
                } else {
                    o = new JSONObject();
                    o.put("items", parsed);
                }
                o.put("_code", code);
                ui.post(() -> cb.done(o, null));
            } catch (Exception e) {
                String msg = e.getMessage() == null ? e.toString() : e.getMessage();
                ui.post(() -> cb.done(null, msg));
            } finally {
                if (c != null) c.disconnect();
            }
        });
    }

    private static byte[] readAll(InputStream is) throws Exception {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int n;
        while ((n = is.read(buf)) > 0) out.write(buf, 0, n);
        return out.toByteArray();
    }

    // ------------------------------------------------------------------ ui

    private void pollLoop() {
        if (!resumed) return;
        refresh();
        ui.postDelayed(this::pollLoop, 2000);
    }

    private void refresh() {
        refreshBt();
        call("/status", "GET", (o, err) -> {
            if (err != null) {
                statusText.setText("нет связи с Pi: " + err);
                bigState.setText(R.string.no_link);
                bigState.setTextColor(0xFF9E9E9E);
                return;
            }
            recording = o.optBoolean("recording", false);
            boolean attached = o.optBoolean("gadget_attached", false);
            double dur = o.optDouble("duration", 0);
            String e = o.optString("error", "");
            String s = "сервер " + base() + (attached ? " · usb-гаджет подключён" : "");
            if (e != null && !e.isEmpty() && !"null".equals(e)) s += "\nошибка: " + e;
            statusText.setText(s);
            renderState(dur, o.optString("file", ""));
            JSONObject d = o.optJSONObject("disk");
            if (d != null && d.has("free")) {
                double gb = d.optDouble("free", 0) / 1073741824.0;
                double hrs = d.optDouble("hours", 0);
                diskText.setText(getString(R.string.disk_free, String.format(Locale.US, "%.1f ГБ", gb), hrs));
            }
        });
    }

    /** Главный индикатор: идёт запись / ожидание звонка / автозапись выключена. */
    private void renderState(double dur, String file) {
        lastDur = dur;
        lastFile = file == null ? "" : file;
        if (recording) {
            String t = getString(R.string.recording_now) + " " + fmt(dur);
            if (file != null && !file.isEmpty() && !"null".equals(file)) t += "\n→ " + file;
            bigState.setText(t);
            bigState.setTextColor(0xFFFF5252);
        } else if (!btPowered) {
            bigState.setText(R.string.bt_off);
            bigState.setTextColor(0xFF8B8B90);
        } else if (!phoneConnected) {
            bigState.setText(R.string.wait_no_phone);
            bigState.setTextColor(0xFFFFC107);
        } else {
            bigState.setText(R.string.wait_call);
            bigState.setTextColor(0xFFB6FF1A);
        }
    }

    // ------------------------------------------------------------------ logs

    interface TextCallback { void done(String text, String err); }

    private void getText(String path, TextCallback cb) {
        final String b = base();
        if (b.isEmpty()) { cb.done(null, getString(R.string.hint_url)); return; }
        io.execute(() -> {
            java.net.HttpURLConnection c = null;
            try {
                c = (java.net.HttpURLConnection) new java.net.URL(b + path).openConnection();
                c.setConnectTimeout(3000);
                c.setReadTimeout(10000);
                int code = c.getResponseCode();
                InputStream is = code < 400 ? c.getInputStream() : c.getErrorStream();
                String body = is == null ? "" : new String(readAll(is), StandardCharsets.UTF_8);
                String err = code < 400 ? null : ("HTTP " + code);
                ui.post(() -> cb.done(body, err));
            } catch (Exception ex) {
                String msg = ex.getMessage() == null ? ex.toString() : ex.getMessage();
                ui.post(() -> cb.done(null, msg));
            } finally {
                if (c != null) c.disconnect();
            }
        });
    }

    private void showLogs() {
        getText("/log?lines=150", (text, err) -> {
            if (text == null && err != null) {
                statusText.setText("логи: " + err);
                return;
            }
            TextView tv = new TextView(this);
            tv.setTypeface(android.graphics.Typeface.MONOSPACE);
            tv.setTextSize(11);
            tv.setText(text == null ? "" : text);
            tv.setTextIsSelectable(true);
            tv.setPadding(24, 16, 24, 16);
            android.widget.ScrollView sv = new android.widget.ScrollView(this);
            sv.addView(tv);
            new AlertDialog.Builder(this)
                    .setTitle("Логи Pi")
                    .setView(sv)
                    .setPositiveButton("Закрыть", null)
                    .show();
        });
    }

    private void dial() {
        String n = numberEdit.getText().toString().trim();
        callNumber = n;
        if (n.isEmpty()) return;
        Intent i = new Intent(Intent.ACTION_CALL, Uri.parse("tel:" + Uri.encode(n)));
        if (checkSelfPermission(Manifest.permission.CALL_PHONE) != PackageManager.PERMISSION_GRANTED) {
            i.setAction(Intent.ACTION_DIAL);
        }
        startActivity(i);
    }

    private void loadList() {
        call("/recordings", "GET", (o, err) -> {
            if (err != null || o == null) return;
            JSONArray arr = o.optJSONArray("items");
            names.clear();
            adapter.clear();
            if (arr != null) {
                for (int k = 0; k < arr.length(); k++) {
                    JSONObject it = arr.optJSONObject(k);
                    if (it == null) continue;
                    String n = it.optString("name", "");
                    double d = it.optDouble("duration", 0);
                    long size = it.optLong("size", 0);
                    names.add(n);
                    adapter.add(n + "\n" + fmt(d) + " · "
                            + String.format(Locale.US, "%.2f МБ", size / 1048576.0));
                }
            }
            if (names.isEmpty()) adapter.add("записей нет");
            adapter.notifyDataSetChanged();
        });
    }

    private void confirmSplit() {
        if (!recording) {
            statusText.setText("запись не идёт — делить нечего");
            return;
        }
        new AlertDialog.Builder(this)
                .setTitle(R.string.split_title)
                .setMessage(R.string.split_msg)
                .setPositiveButton("Разделить", (d, w) -> call("/record/split", "POST", (o, err) -> {
                    if (err != null) statusText.setText("ошибка: " + err);
                    else if (o != null && !o.optBoolean("ok", false)) statusText.setText("ошибка: " + o.optString("error", "?"));
                    else if (o != null) statusText.setText("сохранено: " + o.optString("saved", "") + " → новый: " + o.optString("new", ""));
                    refresh();
                    loadList();
                }))
                .setNegativeButton("Отмена", null)
                .show();
    }

    private void fileMenu(String name) {
        String[] items = {"⬇ Скачать на телефон", "🗑 Удалить", "Отмена"};
        new AlertDialog.Builder(this)
                .setTitle(name)
                .setItems(items, (d, which) -> {
                    if (which == 0) download(name);
                    else if (which == 1) confirmDelete(name);
                })
                .show();
    }

    private void download(String name) {
        try {
            String url = base() + "/recordings/" + Uri.encode(name);
            android.app.DownloadManager dm =
                    (android.app.DownloadManager) getSystemService(DOWNLOAD_SERVICE);
            android.app.DownloadManager.Request r = new android.app.DownloadManager.Request(Uri.parse(url));
            r.setTitle(name);
            r.setDescription("Pi Headset: запись разговора");
            r.setNotificationVisibility(android.app.DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            r.setDestinationInExternalFilesDir(this, android.os.Environment.DIRECTORY_DOWNLOADS, name);
            dm.enqueue(r);
            statusText.setText("скачиваю " + name + "…");
        } catch (Exception e) {
            statusText.setText("скачать не удалось: " + e.getMessage());
        }
    }

    private void confirmDelete(String name) {
        new AlertDialog.Builder(this)
                .setMessage("Удалить " + name + "?")
                .setPositiveButton("Удалить", (d, w) ->
                        call("/recordings/" + Uri.encode(name), "DELETE", (o, err) -> loadList()))
                .setNegativeButton("Отмена", null)
                .show();
    }

    private static String fmt(double sec) {
        int t = (int) Math.round(sec);
        return String.format(Locale.US, "%d:%02d", t / 60, t % 60);
    }

    // ------------------------------------------------------------------ audio controls

    private void setupAudioUi() {
        farVolLabel.setText(getString(R.string.vol_far, 100));
        nearVolLabel.setText(getString(R.string.vol_near, 100));
        farRecLabel.setText(getString(R.string.vol_far_rec, 100));
        nearRecLabel.setText(getString(R.string.vol_near_rec, 100));
        bindSlider(farVol, farVolLabel, R.string.vol_far, "far");
        bindSlider(nearVol, nearVolLabel, R.string.vol_near, "near");
        bindSlider(farRecVol, farRecLabel, R.string.vol_far_rec, "far_rec");
        bindSlider(nearRecVol, nearRecLabel, R.string.vol_near_rec, "near_rec");
        fHighpass.setOnClickListener(v -> toggleFilter("highpass"));
        fNoise.setOnClickListener(v -> toggleFilter("noise"));
        fLevel.setOnClickListener(v -> toggleFilter("level"));
        loadAudio();
    }

    private void bindSlider(android.widget.SeekBar sb, TextView label, int strId, String side) {
        sb.setOnSeekBarChangeListener(new android.widget.SeekBar.OnSeekBarChangeListener() {
            @Override public void onProgressChanged(android.widget.SeekBar s, int p, boolean fromUser) {
                label.setText(getString(strId, p));
                if (fromUser) sendVolume(side, p);
            }
            @Override public void onStartTrackingTouch(android.widget.SeekBar s) { }
            @Override public void onStopTrackingTouch(android.widget.SeekBar s) { }
        });
    }

    private void loadAudio() {
        call("/audio", "GET", (o, err) -> {
            if (o == null) return;
            farVol.setProgress(clamp200((int) Math.round(o.optDouble("far", 1.0) * 100)));
            nearVol.setProgress(clamp200((int) Math.round(o.optDouble("near", 1.0) * 100)));
            farRecVol.setProgress(clamp200((int) Math.round(o.optDouble("far_rec", 1.0) * 100)));
            nearRecVol.setProgress(clamp200((int) Math.round(o.optDouble("near_rec", 1.0) * 100)));
            org.json.JSONObject fl = o.optJSONObject("filters");
            if (fl != null) {
                fHp = fl.optBoolean("highpass", true);
                fNs = fl.optBoolean("noise", true);
                fLv = fl.optBoolean("level", true);
                paintFilters();
            }
        });
    }

    private static int clamp200(int v) {
        return Math.max(0, Math.min(200, v));
    }

    private void sendVolume(String side, int percent) {
        call("/audio/set?side=" + side + "&value=" + (percent / 100.0), "POST", (o, err) -> {
            if (err != null) return;
            if (o != null && o.optBoolean("ok", false) && !o.optBoolean("applied", false)) {
                // узел появится во время звонка — значение применится по его началу
                statusText.setText("громкость " + side + " сохранена (применится при звонке)");
            }
        });
    }

    private boolean fHp = true, fNs = true, fLv = true;

    private void toggleFilter(String name) {
        boolean cur = "highpass".equals(name) ? fHp : "noise".equals(name) ? fNs : fLv;
        boolean on = !cur;
        if ("highpass".equals(name)) fHp = on;
        else if ("noise".equals(name)) fNs = on;
        else fLv = on;
        paintFilters();
        call("/audio/filter?name=" + name + "&on=" + (on ? "1" : "0"), "POST", (o, err) -> { });
    }

    private void paintFilters() {
        paintChip(fHighpass, fHp);
        paintChip(fNoise, fNs);
        paintChip(fLevel, fLv);
    }

    private static void paintChip(Button b, boolean on) {
        if (b == null) return;
        b.setTextColor(on ? 0xFFB6FF1A : 0xFF8B8B90);
        b.setAlpha(on ? 1f : 0.55f);
    }

    // ------------------------------------------------------------------ bluetooth

    private void refreshBt() {
        call("/bt/status", "GET", (o, err) -> {
            if (err != null || o == null) {
                btText.setText("Bluetooth: нет связи");
                return;
            }
            JSONObject ph = o.optJSONObject("phone");
            JSONObject hs = o.optJSONObject("headset");
            btPowered = o.optBoolean("powered", true);
            phoneConnected = ph != null && ph.optBoolean("connected");
            boolean hsConn = hs != null && hs.optBoolean("connected");
            android.text.SpannableStringBuilder sb = new android.text.SpannableStringBuilder();
            if (!btPowered) sb.append("BT выкл · ");
            sb.append("Тел: ").append(btName(ph)).append(" ");
            appendMark(sb, phoneConnected);
            sb.append("  ·  Науш: ").append(btName(hs)).append(" ");
            appendMark(sb, hsConn);
            if (o.optBoolean("scanning")) sb.append(" · идёт поиск…");
            btText.setText(sb);
            renderState(lastDur, lastFile);
        });
    }

    /** Зелёная галочка / красный крестик как отдельный span. */
    private static void appendMark(android.text.SpannableStringBuilder sb, boolean ok) {
        int start = sb.length();
        sb.append(ok ? "✓" : "✗");
        sb.setSpan(new android.text.style.ForegroundColorSpan(ok ? 0xFFB6FF1A : 0xFFFF5252),
                start, sb.length(), android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
    }

    private static String btName(JSONObject d) {
        if (d == null) return "?";
        String n = d.optString("name", "");
        if (n.isEmpty()) n = d.optString("mac", "");
        return n;
    }

    private void showBtDialog() {
        call("/bt/status", "GET", (o, err) -> {
            if (o == null) {
                statusText.setText("ошибка Bluetooth: " + err);
                return;
            }
            final JSONArray found = o.optJSONArray("found");
            final JSONArray known = o.optJSONArray("devices");
            final java.util.ArrayList<String> labels = new java.util.ArrayList<>();
            final java.util.ArrayList<String> macs = new java.util.ArrayList<>();
            boolean scanning = o.optBoolean("scanning");
            boolean powered = o.optBoolean("powered", true);
            labels.add(powered ? "🔌 Выключить Bluetooth" : "🔌 Включить Bluetooth");
            macs.add("power");
            labels.add("↻ Обновить");
            macs.add("refresh");
            labels.add(scanning ? "⏳ Идёт поиск…" : "🔍 Поиск устройств");
            macs.add("");
            // сначала найденные, потом уже известные
            java.util.HashSet<String> seen = new java.util.HashSet<>();
            for (JSONArray arr : new JSONArray[]{found, known}) {
                if (arr == null) continue;
                for (int k = 0; k < arr.length(); k++) {
                    JSONObject d = arr.optJSONObject(k);
                    if (d == null) continue;
                    String mac = d.optString("mac", "");
                    if (mac.isEmpty() || !seen.add(mac)) continue;
                    String name = d.optString("name", mac);
                    String role = d.optString("role", "");
                    boolean conn = d.optBoolean("connected", false);
                    boolean paired = d.optBoolean("paired", false);
                    String tag = "phone".equals(role) ? " [телефон]" : "headset".equals(role) ? " [наушники]" : "";
                    String st = conn ? " — подключено" : (paired ? " — отключено" : " — новое");
                    labels.add(name + tag + st);
                    macs.add(mac);
                }
            }
            new AlertDialog.Builder(this)
                    .setTitle("Bluetooth")
                    .setItems(labels.toArray(new String[0]), (dialog, which) -> {
                        String mac = macs.get(which);
                        if ("power".equals(mac)) toggleBtPower();
                        else if ("refresh".equals(mac)) { refresh(); refreshBt(); loadList(); }
                        else if (mac.isEmpty()) startBtScan();
                        else btAction(mac);
                    })
                    .setNegativeButton("Закрыть", null)
                    .show();
        });
    }

    private void toggleBtPower() {
        boolean on = !btPowered;
        statusText.setText(on ? "включаю Bluetooth…" : "выключаю Bluetooth…");
        call("/bt/power?on=" + (on ? "1" : "0"), "POST", (o, rerr) -> {
            if (rerr != null) statusText.setText("ошибка: " + rerr);
            refreshBt();
            refresh();
        });
    }

    private void startBtScan() {
        call("/bt/scan", "POST", (o, err) -> {
            statusText.setText("поиск Bluetooth-устройств…");
            waitScan();
        });
    }

    private void waitScan() {
        if (!resumed) return;
        call("/bt/status", "GET", (o, err) -> {
            if (o != null && !o.optBoolean("scanning")) {
                statusText.setText("поиск завершён");
                showBtDialog();
            } else {
                ui.postDelayed(this::waitScan, 1500);
            }
        });
    }

    private void btAction(String mac) {
        call("/bt/status", "GET", (o, err) -> {
            boolean connected = false;
            if (o != null) {
                JSONArray devs = o.optJSONArray("devices");
                if (devs != null) {
                    for (int k = 0; k < devs.length(); k++) {
                        JSONObject d = devs.optJSONObject(k);
                        if (d != null && mac.equals(d.optString("mac"))) connected = d.optBoolean("connected");
                    }
                }
            }
            final boolean was = connected;
            String path = (was ? "/bt/disconnect?mac=" : "/bt/connect?mac=") + Uri.encode(mac);
            statusText.setText(was ? "отключаю…" : "подключаю… (до 25 с)");
            call(path, "POST", (r, rerr) -> {
                if (rerr != null) statusText.setText("ошибка: " + rerr);
                else if (r != null && !r.optBoolean("ok", false)) statusText.setText("не удалось: " + r.optString("error", "?"));
                else statusText.setText(was ? "отключено" : "подключено");
                refresh();
                refreshBt();
            });
        });
    }

    // ------------------------------------------------------------------ phone state (автозапись)

    @SuppressWarnings("deprecation")
    private void setupCallWatch() {
        if (checkSelfPermission(Manifest.permission.READ_PHONE_STATE)
                != PackageManager.PERMISSION_GRANTED) return;
        if (phoneListener != null) return;
        phoneListener = new PhoneStateListener() {
            @Override
            public void onCallStateChanged(int state, String phoneNumber) {
                if (phoneNumber != null && !phoneNumber.isEmpty()) callNumber = phoneNumber;
                if (state == TelephonyManager.CALL_STATE_OFFHOOK) autoStart();
                else if (state == TelephonyManager.CALL_STATE_IDLE) autoStop();
            }
        };
        TelephonyManager tm = (TelephonyManager) getSystemService(TELEPHONY_SERVICE);
        if (tm != null) tm.listen(phoneListener, PhoneStateListener.LISTEN_CALL_STATE);
    }

    private void autoStart() {
        if (recording || autoBusy) return;
        autoBusy = true;
        bigState.setText("Звонок — запускаю запись…");
        bigState.setTextColor(0xFFFF5252);
        String n = callNumber == null ? "" : callNumber;
        String url = "/record/start" + (n.isEmpty() ? "" : "?number=" + Uri.encode(n));
        call(url, "POST", (o, err) -> {
            autoBusy = false;
            refresh();
        });
    }

    private void autoStop() {
        if (!recording || autoBusy) return;
        autoBusy = true;
        call("/record/stop", "POST", (o, err) -> {
            autoBusy = false;
            refresh();
            loadList();
        });
    }

    // ------------------------------------------------------------------ permissions

    private void requestPermissionsIfNeeded() {
        ArrayList<String> need = new ArrayList<>();
        for (String p : new String[]{Manifest.permission.READ_PHONE_STATE,
                Manifest.permission.CALL_PHONE, Manifest.permission.READ_CALL_LOG}) {
            if (checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) need.add(p);
        }
        if (!need.isEmpty()) requestPermissions(need.toArray(new String[0]), REQ_PERMS);
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        setupCallWatch();
    }
}
