package app.merka.bridge;

import android.app.Notification;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;
import org.json.JSONObject;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.time.Instant;
import java.time.ZoneId;

public final class ClockListener extends NotificationListenerService {
    static final String CLOCK = "com.android.deskclock";

    private final android.os.Handler handler = new android.os.Handler(android.os.Looper.getMainLooper());
    private boolean listening;
    private final BroadcastReceiver unlock = new BroadcastReceiver() {
        @Override public void onReceive(Context context, Intent intent) {
            if (!listening || !Intent.ACTION_USER_PRESENT.equals(intent.getAction())) return;
            handler.removeCallbacks(update);
            handler.postDelayed(update, 500);
        }
    };
    private final Runnable update = new Runnable() {
        @Override public void run() {
            android.os.PowerManager power = getSystemService(android.os.PowerManager.class);
            android.app.KeyguardManager lock = getSystemService(android.app.KeyguardManager.class);
            if (power.isInteractive() && !power.isPowerSaveMode() && !lock.isKeyguardLocked()) {
                NutritionWidget.refreshIfVisible(ClockListener.this);
            }
            handler.postDelayed(this, 60000);
        }
    };

    private void stopWidgetUpdates() {
        handler.removeCallbacks(update);
        if (listening) {
            listening = false;
            unregisterReceiver(unlock);
        }
    }

    @Override public void onListenerDisconnected() {
        stopWidgetUpdates();
        super.onListenerDisconnected();
    }

    @Override public void onDestroy() {
        stopWidgetUpdates();
        super.onDestroy();
    }

    @Override public void onListenerConnected() {
        handler.removeCallbacks(update);
        if (!listening) {
            IntentFilter filter = new IntentFilter(Intent.ACTION_USER_PRESENT);
            if (android.os.Build.VERSION.SDK_INT >= 33) registerReceiver(unlock, filter, Context.RECEIVER_NOT_EXPORTED);
            else registerReceiver(unlock, filter);
            listening = true;
        }
        handler.post(update);
        getSharedPreferences("status", MODE_PRIVATE).edit().putLong("listener_connected", System.currentTimeMillis()).apply();
        StatusBarNotification[] active = getActiveNotifications();
        if (active != null) for (StatusBarNotification event : active) {
            if (System.currentTimeMillis() - event.getPostTime() <= 600_000) onNotificationPosted(event);
        }
        DeliveryJob.schedule(this);
    }

    @Override public void onNotificationPosted(StatusBarNotification event) {
        if (!CLOCK.equals(event.getPackageName())) return;
        Notification n = event.getNotification();
        boolean alarm = Notification.CATEGORY_ALARM.equals(n.category);
        boolean fullscreen = n.fullScreenIntent != null;
        boolean ongoing = (n.flags & Notification.FLAG_ONGOING_EVENT) != 0;
        getSharedPreferences("status", MODE_PRIVATE).edit()
            .putLong("last_clock_post", event.getPostTime())
            .putBoolean("last_category_alarm", alarm)
            .putBoolean("last_fullscreen", fullscreen)
            .putBoolean("last_ongoing", ongoing).apply();
        if (!fullscreen || !ongoing || (n.flags & Notification.FLAG_FOREGROUND_SERVICE) == 0) return;
        try {
            byte[] hash = MessageDigest.getInstance("SHA-256").digest(event.getKey().getBytes(StandardCharsets.UTF_8));
            StringBuilder id = new StringBuilder("xiaomi:");
            for (byte value : hash) id.append(String.format("%02x", value & 255));
            id.append(":").append(event.getPostTime());
            JSONObject payload = new JSONObject();
            payload.put("event", "alarm_started");
            payload.put("event_id", id.toString());
            payload.put("timestamp", Instant.ofEpochMilli(event.getPostTime()).toString());
            payload.put("timezone", ZoneId.systemDefault().getId());
            DeliveryJob.enqueue(this, payload);
        } catch (Exception ignored) { }
    }
}
