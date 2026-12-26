package app.merka.bridge;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

public final class BootReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        android.service.notification.NotificationListenerService.requestRebind(new android.content.ComponentName(context, ClockListener.class));
        DeliveryJob.schedule(context);
    }
}
