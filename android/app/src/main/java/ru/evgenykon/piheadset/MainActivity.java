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
    private TextView statusText;
    private Button recBtn;
    private TextView btText;
    private CheckBox autoRec;
    private ListView list;

    private ArrayAdapter<String> adapter;
    private final ArrayList<String> names = new ArrayList<>();
    private final Handler ui = new Handler(Looper.getMainLooper());
    private final ExecutorService io = Executors.newSingleThreadExecutor();

    private boolean recording;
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
        recBtn = findViewById(R.id.recBtn);
        btText = findViewById(R.id.btText);
        autoRec = findViewById(R.id.autoRec);
        list = findViewById(R.id.list);

        adapter = new ArrayAdapter<>(this, android.R.layout.simple_list_item_1, new ArrayList<>());
        list.setAdapter(adapter);

        urlEdit.setText(prefs.getString("url", ""));
        autoRec.setChecked(prefs.getBoolean("auto", false));

        findViewById(R.id.saveBtn).setOnClickListener(v -> saveUrl());
        findViewById(R.id.btBtn).setOnClickListener(v -> showBtDialog());
        recBtn.setOnClickListener(v -> toggleRecord());
        findViewById(R.id.callBtn).setOnClickListener(v -> dial());
        autoRec.setOnCheckedChangeListener((b, checked) -> {
            prefs.edit().putBoolean("auto", checked).apply();
            if (checked) setupCallWatch();
        });
        list.setOnItemClickListener((p, v, pos, id) -> {
            if (pos < names.size()) {
                Intent i = new Intent(Intent.ACTION_VIEW,
                        Uri.parse(base() + "/recordings/" + Uri.encode(names.get(pos))));
                startActivity(i);
            }
        });
        list.setOnItemLongClickListener((p, v, pos, id) -> {
            if (pos < names.size()) confirmDelete(names.get(pos));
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
    }

    @Override
    protected void onPause() {
        super.onPause();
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
                return;
            }
            recording = o.optBoolean("recording", false);
            boolean attached = o.optBoolean("gadget_attached", false);
            double dur = o.optDouble("duration", 0);
            String e = o.optString("error", "");
            String s = (recording ? "● ЗАПИСЬ " + fmt(dur) : "не пишет")
                    + " · телефон " + (attached ? "подключён" : "не подключён")
                    + " · " + base();
            if (e != null && !e.isEmpty() && !"null".equals(e)) s += "\nошибка: " + e;
            statusText.setText(s);
            updateRecButton();
        });
    }

    private void updateRecButton() {
        if (recording) {
            recBtn.setText(R.string.stop);
            recBtn.setBackgroundColor(0xFF37474F);
        } else {
            recBtn.setText(R.string.record);
            recBtn.setBackgroundColor(0xFFC62828);
        }
    }

    private void toggleRecord() {
        if (base().isEmpty()) {
            statusText.setText("сначала укажите адрес Pi");
            return;
        }
        String path = recording ? "/record/stop" : "/record/start";
        call(path, "POST", (o, err) -> {
            if (err != null) {
                statusText.setText("ошибка: " + err);
            } else if (o != null && !o.optBoolean("ok", false)) {
                statusText.setText("ошибка: " + o.optString("error", "?"));
            }
            refresh();
            if (recording) loadList();
        });
    }

    private void dial() {
        String n = numberEdit.getText().toString().trim();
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

    // ------------------------------------------------------------------ bluetooth

    private void refreshBt() {
        call("/bt/status", "GET", (o, err) -> {
            if (err != null || o == null) {
                btText.setText("Bluetooth: нет связи");
                return;
            }
            JSONObject ph = o.optJSONObject("phone");
            JSONObject hs = o.optJSONObject("headset");
            String s = "Тел: " + btName(ph) + (ph != null && ph.optBoolean("connected") ? " ✓" : " —")
                    + " · Науш: " + btName(hs) + (hs != null && hs.optBoolean("connected") ? " ✓" : " —");
            if (o.optBoolean("scanning")) s += " · идёт поиск…";
            btText.setText(s);
        });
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
                        if (mac.isEmpty()) startBtScan();
                        else btAction(mac);
                    })
                    .setNegativeButton("Закрыть", null)
                    .show();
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
        if (autoRec == null || !autoRec.isChecked()) return;
        if (checkSelfPermission(Manifest.permission.READ_PHONE_STATE)
                != PackageManager.PERMISSION_GRANTED) return;
        if (phoneListener != null) return;
        phoneListener = new PhoneStateListener() {
            @Override
            public void onCallStateChanged(int state, String phoneNumber) {
                if (!autoRec.isChecked()) return;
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
        call("/record/start", "POST", (o, err) -> {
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
                Manifest.permission.CALL_PHONE}) {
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
