package app.merka.bridge;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.provider.Settings;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

public final class MainActivity extends Activity {
    private int dp(int value) { return Math.round(value * getResources().getDisplayMetrics().density); }
    private TextView sync;

    private static String localTime(long stamp) {
        return java.time.Instant.ofEpochMilli(stamp).atZone(java.time.ZoneId.systemDefault())
                .format(java.time.format.DateTimeFormatter.ofPattern("dd.MM HH:mm"));
    }

    private String alarmStatus() {
        android.content.SharedPreferences prefs=getSharedPreferences("status", MODE_PRIVATE);
        int code=prefs.getInt("last_http_status",0);
        long received=prefs.getLong("last_delivery",0);
        StringBuilder note=new StringBuilder();
        if(received>0)note.append("\nБудильник · ").append(localTime(received))
                .append(code>=200 && code<300 ? " · доставлено" : " · ответ "+code);
        java.util.Map<String,?> history=getSharedPreferences("rejected_events", MODE_PRIVATE).getAll();
        if(history.isEmpty())return note.toString();
        int late=0, lastCode=0; long last=0;
        for(Object value:history.values()){
            if(!(value instanceof String))continue;
            try {
                org.json.JSONObject event=new org.json.JSONObject((String)value);
                long rejected=event.getLong("received_at");
                int http=event.getInt("http_status");
                if(rejected>last){last=rejected;lastCode=http;}
                long clock=java.time.Instant.parse(event.getJSONObject("payload").getString("timestamp")).toEpochMilli();
                if(http==422 && rejected-clock>600000L)late++;
            } catch (org.json.JSONException | java.time.DateTimeException ignored) { }
        }
        note.append("\nАрхив отказов: ").append(history.size());
        if(late>0)note.append(", с задержкой >10 мин: ").append(late);
        if(last>0)note.append(". Последний: ").append(localTime(last)).append(" · ").append(lastCode);
        return note.toString();
    }

    private static final int IMPORT_CONFIG = 17;

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request != IMPORT_CONFIG || result != RESULT_OK || data == null || data.getData() == null) return;
        android.net.Uri uri = data.getData();
        if (!"content".equals(uri.getScheme())) return;
        new Thread(() -> {
            try (java.io.InputStream input = getContentResolver().openInputStream(uri)) {
                byte[] buffer = new byte[16384];
                int size = 0;
                while (size < buffer.length) {
                    int n = input.read(buffer, size, buffer.length - size);
                    if (n < 0) break;
                    if (n == 0) throw new java.io.IOException();
                    size += n;
                }
                if (size >= buffer.length) throw new java.io.IOException();
                org.json.JSONObject raw = new org.json.JSONObject(new String(buffer, 0, size, java.nio.charset.StandardCharsets.UTF_8));
                java.net.URI url = new java.net.URI(raw.getString("url"));
                String auth = raw.getJSONObject("headers").getString("Authorization");
                if (!"https".equals(url.getScheme()) || url.getHost() == null || url.getUserInfo() != null ||
                        url.getFragment() != null || url.getQuery() != null || !"/foodbot/ingest/alarm".equals(url.getRawPath()) ||
                        !auth.matches("Bearer [A-Za-z0-9._~+/=-]{32,512}")) throw new java.io.IOException();
                String config = new org.json.JSONObject().put("endpoint", url.toASCIIString()).put("token", auth.substring(7)).toString();
                runOnUiThread(() -> {
                    if (isFinishing() || isDestroyed()) return;
                    new android.app.AlertDialog.Builder(this).setTitle("Подключить Мерку?")
                        .setMessage("Сервер: " + url.getRawAuthority() + "\nСверьте адрес со своим сервером.")
                        .setNegativeButton("Отмена", null)
                        .setPositiveButton("Подключить", (d, w) -> saveConfig(config)).show();
                });
            } catch (Exception error) {
                runOnUiThread(() -> android.widget.Toast.makeText(this, "Проверьте файл подключения из /connect", android.widget.Toast.LENGTH_LONG).show());
            }
        }).start();
    }

    private void saveConfig(String config) {
        java.io.File file = new java.io.File(getFilesDir(), "config.json");
        if (file.exists()) return;
        android.util.AtomicFile target = new android.util.AtomicFile(file);
        java.io.FileOutputStream out = null;
        try {
            out = target.startWrite();
            out.write(config.getBytes(java.nio.charset.StandardCharsets.UTF_8));
            target.finishWrite(out);
            recreate();
        } catch (java.io.IOException error) {
            if (out != null) target.failWrite(out);
            android.widget.Toast.makeText(this, "Не удалось сохранить подключение", android.widget.Toast.LENGTH_LONG).show();
        }
    }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setPadding(dp(20),dp(24),dp(20),dp(24));
        android.widget.ScrollView scroll = new android.widget.ScrollView(this);
        scroll.addView(layout);
        if (android.os.Build.VERSION.SDK_INT>=35) scroll.setOnApplyWindowInsetsListener((v, insets) -> {
            android.graphics.Insets bars=insets.getInsets(android.view.WindowInsets.Type.systemBars() | android.view.WindowInsets.Type.displayCutout());
            v.setPadding(bars.left,bars.top,bars.right,bars.bottom);
            return insets;
        });
        TextView title = new TextView(this);
        title.setText("Мерка"); title.setTextSize(28); title.setTypeface(android.graphics.Typeface.DEFAULT_BOLD);
        layout.addView(title);
        TextView text = new TextView(this);
        text.setText("Будильник Xiaomi · передаётся только факт звонка, без текста уведомлений.\n\nПодключение: " + (new java.io.File(getFilesDir(), "config.json").exists() ? "настроено" : "ожидает настройки"));
        text.append(alarmStatus());
        text.setTextSize(15); text.setPadding(0,dp(8),0,dp(14));
        layout.addView(text);
        if (!new java.io.File(getFilesDir(), "config.json").exists()) {
            Button connect = new Button(this);
            connect.setText("Выбрать файл из /connect");
            connect.setOnClickListener(v -> startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT)
                .addCategory(Intent.CATEGORY_OPENABLE).setType("*/*"), IMPORT_CONFIG));
            layout.addView(connect);
            setContentView(scroll);
            return;
        }
        Button permission = new Button(this);
        permission.setText("Доступ к событиям будильника");
        permission.setOnClickListener(v -> startActivity(new Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)));
        layout.addView(permission);
        TextView widgets = new TextView(this);
        widgets.setText("Виджеты"); widgets.setTextSize(21); widgets.setPadding(0,dp(24),0,dp(8));
        layout.addView(widgets);
        sync = new TextView(this);
        sync.setTextSize(15); sync.setPadding(0,0,0,dp(14)); layout.addView(sync);
        Button widget = new Button(this);
        widget.setText("Добавить КБЖУ 2×2");
        widget.setOnClickListener(v -> {
            android.appwidget.AppWidgetManager manager = android.appwidget.AppWidgetManager.getInstance(this);
            if (!manager.requestPinAppWidget(new android.content.ComponentName(this, NutritionWidget.class), null, null))
                text.append("\nОткрой виджеты рабочего стола и выбери Мерка · КБЖУ.");
        });
        layout.addView(widget);
        Button walk = new Button(this);
        walk.setText("Добавить Шаги 4×2");
        walk.setOnClickListener(v -> {
            android.appwidget.AppWidgetManager manager = android.appwidget.AppWidgetManager.getInstance(this);
            if (!manager.requestPinAppWidget(new android.content.ComponentName(this, WalkWidget.class), null, null))
                text.append("\nОткрой виджеты рабочего стола и выбери Мерка · Шаги.");
        });
        layout.addView(walk);
        android.widget.CheckBox live = new android.widget.CheckBox(this);
        android.content.SharedPreferences prefs = getSharedPreferences("nutrition", MODE_PRIVATE);
        live.setChecked(prefs.getBoolean("live", true));
        live.setText("Обновлять при разблокировке и раз в минуту на активном экране без энергосбережения");
        live.setOnCheckedChangeListener((button, checked) -> prefs.edit().putBoolean("live", checked).apply());
        layout.addView(live);
        TextView help = new TextView(this);
        help.setText("Касание виджета запрашивает данные с сервера. За отправку шагов отвечает HC Webhook: When to sync → Interval → 15 → Save. Для отправки сейчас нажми Sync now в HC Webhook.");
        help.setPadding(0,dp(18),0,0); layout.addView(help);
        setContentView(scroll);
        DeliveryJob.schedule(this);
    }

    @Override public void onResume() {
        super.onResume();
        if (sync == null) return;
        sync.setText("Пока нет обновлений с сервера.");
        try {
            String raw=getSharedPreferences("nutrition", MODE_PRIVATE).getString("last", null);
            if(raw!=null){
                org.json.JSONObject data=new org.json.JSONObject(raw);
                String date=java.time.LocalDate.parse(data.getString("day")).format(java.time.format.DateTimeFormatter.ofPattern("dd.MM"));
                org.json.JSONObject walk=data.optJSONObject("walk");
                sync.setText("Последний ответ сервера: "+date+" в "+data.getString("time")+
                    (walk==null?"":"\nДанные шагов на "+walk.optString("sync","—")));
            }
        } catch (org.json.JSONException | java.time.DateTimeException ignored) { }
        android.service.notification.NotificationListenerService.requestRebind(new android.content.ComponentName(this, ClockListener.class));
    }
}
