package app.merka.bridge;

import android.app.PendingIntent;
import android.appwidget.*;
import android.content.*;
import android.graphics.*;
import android.widget.RemoteViews;
import java.io.*;
import java.net.URL;
import java.nio.file.Files;
import java.nio.charset.StandardCharsets;
import java.time.*;
import java.util.concurrent.atomic.AtomicBoolean;
import javax.net.ssl.HttpsURLConnection;
import org.json.*;

public final class NutritionWidget extends AppWidgetProvider {
    private static final AtomicBoolean busy = new AtomicBoolean();
    private static final String REFRESH = "app.merka.bridge.REFRESH";
    private static final int LIGHT = 0xfff2f4f7, MUTED = 0xffbac2cb;
    private static final int ACCENT = 0xff79bfa4;
    private static final String[] LABELS = {"Ккал", "Белки", "Жиры", "Углеводы"};

    private static JSONObject fetch(Context context) throws Exception {
        JSONObject config = new JSONObject(new String(Files.readAllBytes(new File(context.getFilesDir(), "config.json").toPath()), StandardCharsets.UTF_8));
        URL base = new URL(config.getString("endpoint"));
        if (!"https".equals(base.getProtocol()) || !base.getPath().endsWith("/ingest/alarm") || base.getUserInfo()!=null) throw new IOException();
        HttpsURLConnection conn = (HttpsURLConnection)new URL(base,"widget").openConnection();
        try {
            conn.setInstanceFollowRedirects(false);
            conn.setUseCaches(false);
            conn.setRequestProperty("X-Foodbot-Walk","1");
            conn.setConnectTimeout(3000);
            conn.setReadTimeout(3500);
            conn.setRequestMethod("POST");
            conn.setRequestProperty("Authorization", "Bearer " + config.getString("token"));
            if (conn.getResponseCode()!=200) throw new IOException();
            try (InputStream input=conn.getInputStream()) {
                ByteArrayOutputStream data=new ByteArrayOutputStream();
                byte[] bytes=new byte[512]; int n;
                while ((n=input.read(bytes))!=-1) {
                    if (data.size()+n>8192) throw new IOException();
                    data.write(bytes,0,n);
                }
                return new JSONObject(data.toString("UTF-8"));
            }
        } finally {conn.disconnect();}
    }

    static void text(Canvas c,String s,float x,float y,float size,int color,boolean right) {
        Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setColor(color); p.setTextSize(size); p.setTypeface(Typeface.create("sans-serif-medium",0));
        float available = right ? (y < 70 ? 218 : 232) : 404;
        if (p.measureText(s)>available) p.setTextSize(size*available/p.measureText(s));
        if(right) p.setTextAlign(Paint.Align.RIGHT);
        c.drawText(s,x,y,p);
    }

    private static void render(Context ctx,JSONObject data,boolean offline) throws Exception {
        Intent action = new Intent(ctx,NutritionWidget.class).setAction(REFRESH);
        PendingIntent tap = PendingIntent.getBroadcast(ctx,0,action,PendingIntent.FLAG_IMMUTABLE);
        try {
            WalkWidget.draw(ctx,data,tap,offline);
        } catch (Exception ignored) {
            android.util.Log.w("FoodWidget","Cannot display steps");
        }
        try {
            WideWidget.draw(ctx,data,tap,offline);
        } catch (Exception ignored) {
            android.util.Log.w("FoodWidget","Cannot display nutrition summary");
        }
        ComponentName name = new ComponentName(ctx,NutritionWidget.class);
        AppWidgetManager manager = AppWidgetManager.getInstance(ctx);
        if (manager.getAppWidgetIds(name).length == 0) return;
        Bitmap bitmap=Bitmap.createBitmap(480,480,Bitmap.Config.ARGB_8888);
        Canvas c=new Canvas(bitmap);
        Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setColor(0xff1b1e22); c.drawRoundRect(0,0,480,480,68,68,p);
        StringBuilder desc=new StringBuilder("КБЖУ сегодня");

        if(data==null || !LocalDate.now(ZoneId.of(data.getString("timezone"))).toString().equals(data.getString("day"))) {
            text(c,"СЕГОДНЯ",36,59,28,ACCENT,false);
            text(c,"КБЖУ",36,203,62,LIGHT,false);
            text(c,"Коснись для обновления",36,278,31,MUTED,false);
        } else {
            String stamp=(offline ? "Сбой · " : "На ") + data.getString("time");
            text(c,stamp,444,59,27,offline ? 0xfff2b866 : MUTED,true);
            if (offline) desc.append(". Не обновлено. Данные на ").append(data.getString("time"));
            for(int i=0;i<4;i++) {
                int used=data.getJSONArray("used").getInt(i), goal=data.getJSONArray("goal").getInt(i);
                String value = (data.getJSONArray("partial").getBoolean(i) ? "≥" : "") + used;
                desc.append(". ").append(LABELS[i]).append(" ").append(value).append(" из ").append(goal);
                float y= i==0?150:191+i*73;
                if(i==0){
                    int left=goal-used;
                    String label=left<0?"Выше цели":left==0?"Сегодня":"Осталось";
                    String balance=left==0?"Цель достигнута":Math.abs(left)+" ккал";
                    text(c,label,36,59,30,left<0?0xfff2b866:ACCENT,false);
                    text(c,balance,34,y,left==0?45:balance.length()>9?56:68,LIGHT,false);
                    text(c,value+" / "+goal+" ккал",36,217,27,MUTED,false);
                    desc.append(". ").append(label).append(" ").append(balance);
                } else {
                    text(c,LABELS[i],36,y,31,MUTED,false);
                    text(c,value+" / "+goal+" г",444,y,value.length()>3?28:31,LIGHT,true);
                }
                float top=y+12, bottom=top+(i==0?16:12);
                p.setColor(0xff343e42); c.drawRoundRect(36,top,444,bottom,8,8,p);
                p.setColor(used>goal?0xfff2b866:ACCENT);
                c.drawRoundRect(36,top,36+408*Math.min(1f,used/(float)Math.max(goal,1)),bottom,8,8,p);
            }
        }
        RemoteViews view=new RemoteViews(ctx.getPackageName(),R.layout.nutrition);
        view.setImageViewBitmap(R.id.card,bitmap);
        view.setContentDescription(R.id.card,desc.toString());
        view.setOnClickPendingIntent(R.id.card,tap);
        manager.updateAppWidget(name,view);
    }

    private static volatile long lastAutomatic;

    static void refreshIfVisible(Context ctx) {
        ComponentName name = new ComponentName(ctx, NutritionWidget.class);
        AppWidgetManager manager=AppWidgetManager.getInstance(ctx);
        if (manager.getAppWidgetIds(name).length == 0 && manager.getAppWidgetIds(new ComponentName(ctx,WalkWidget.class)).length==0
                && manager.getAppWidgetIds(new ComponentName(ctx,WideWidget.class)).length==0) return;
        if (ctx.getSharedPreferences("nutrition", Context.MODE_PRIVATE).getBoolean("live", true)) {
            long now = android.os.SystemClock.elapsedRealtime();
            if (lastAutomatic > 0 && now - lastAutomatic < 15000) return;
            lastAutomatic = now;
            ctx.sendBroadcast(new Intent(REFRESH).setComponent(name));
        }
    }

    @Override public void onReceive(Context ctx,Intent intent) {
        String action=intent.getAction();
        if (!REFRESH.equals(action) && !AppWidgetManager.ACTION_APPWIDGET_UPDATE.equals(action)) {
            super.onReceive(ctx,intent);return;
        }
        if(!busy.compareAndSet(false,true)) return;
        PendingResult result=goAsync();
        new Thread(()->{
            SharedPreferences cache=ctx.getSharedPreferences("nutrition",Context.MODE_PRIVATE);
            try {
                JSONObject data=fetch(ctx);
                render(ctx,data,false);
                cache.edit().putString("last",data.toString()).commit();
            } catch(Exception failure) {
                try {
                    String saved=cache.getString("last",null);
                    render(ctx,saved==null?null:new JSONObject(saved),true);
                } catch(Exception ignored) {android.util.Log.w("FoodWidget","Cannot render snapshot");}
            } finally {busy.set(false);result.finish();}
        }).start();
    }
}
