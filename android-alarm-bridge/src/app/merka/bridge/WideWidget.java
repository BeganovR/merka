package app.merka.bridge;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Typeface;
import android.widget.RemoteViews;
import java.time.LocalDate;
import java.time.ZoneId;
import org.json.JSONObject;
import org.json.JSONException;

public final class WideWidget extends AppWidgetProvider {
    private static final int LIGHT=0xfff5f7fa, MUTED=0xffb7c1cc, MINT=0xff87dfba;
    private static final int TRACK=0xff36414b, WARNING=0xfff2b866;
    private static final String[] LABELS={"Ккал","Белки","Жиры","Углеводы"};

    @Override public void onUpdate(Context ctx, AppWidgetManager manager,int[] ids) {
        ctx.sendBroadcast(new Intent(AppWidgetManager.ACTION_APPWIDGET_UPDATE).setComponent(new ComponentName(ctx,NutritionWidget.class)));
    }

    private static void bar(Canvas c,Paint p,int x,int y,int width,int h,int used,int goal) {
        float radius=h/2f;
        p.setColor(TRACK); c.drawRoundRect(x,y,x+width,y+h,radius,radius,p);
        if(used<=0 || goal<=0) return;
        p.setColor(used>goal?WARNING:MINT);
        c.drawRoundRect(x,y,x+width*Math.min(1f,(float)used/goal),y+h,radius,radius,p);
    }

    private static String paint(Canvas c,JSONObject data,boolean offline)throws JSONException {
        Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setTypeface(Typeface.create("sans-serif-medium",0));
        p.setColor(0xff191e24);c.drawRoundRect(0,0,960,450,50,50,p);
        Paint.Align left=Paint.Align.LEFT,right=Paint.Align.RIGHT;
        if(data==null){
            String prompt="Питание · коснись для обновления";
            WalkWidget.label(c,p,prompt,480,239,40,MUTED,Paint.Align.CENTER,880);
            return prompt;
        }
        String time=(offline?"Нет обновления · ":"На ")+data.getString("time");
        WalkWidget.label(c,p,"ПИТАНИЕ СЕГОДНЯ",44,54,27,MUTED,left,410);
        WalkWidget.label(c,p,time,916,54,27,offline?WARNING:MUTED,right,435);
        StringBuilder desc=new StringBuilder("КБЖУ сегодня. "+time);
        for(int i=0;i<4;i++) {
            int used=data.getJSONArray("used").getInt(i), goal=data.getJSONArray("goal").getInt(i);
            String value=(data.getJSONArray("partial").getBoolean(i)?"≥":"")+WalkWidget.number(used);
            desc.append(". ").append(LABELS[i]).append(" ").append(value).append(" из ").append(goal);
            if(i==0){
                int leftKcal=goal-used;
                String status=leftKcal==0?"Цель достигнута":(leftKcal>0?"Осталось ":"Выше цели на ")+WalkWidget.number(Math.abs(leftKcal))+" ккал";
                WalkWidget.label(c,p,value+" ккал",40,147,72,LIGHT,left,455);
                WalkWidget.label(c,p,status,916,139,36,leftKcal<0?WARNING:MINT,right,395);
                bar(c,p,44,177,872,20,used,goal);
                WalkWidget.label(c,p,"Цель "+WalkWidget.number(goal)+" ккал",916,239,28,MUTED,right,435);
                desc.append(". ").append(status);
            }else{
                int x=44+(i-1)*300;
                WalkWidget.label(c,p,LABELS[i],x,304,30,MUTED,left,272);
                WalkWidget.label(c,p,value+" / "+goal+" г",x,363,40,LIGHT,left,272);
                bar(c,p,x,387,272,13,used,goal);
            }
        }
        return desc.toString();
    }

    static void draw(Context ctx,JSONObject data,PendingIntent tap,boolean offline)throws Exception {
        AppWidgetManager manager=AppWidgetManager.getInstance(ctx);
        ComponentName name=new ComponentName(ctx,WideWidget.class);
        if(manager.getAppWidgetIds(name).length==0)return;
        if(data!=null&&!LocalDate.now(ZoneId.of(data.getString("timezone"))).toString().equals(data.getString("day")))data=null;
        Bitmap bm=Bitmap.createBitmap(960,450,Bitmap.Config.ARGB_8888);
        String desc=paint(new Canvas(bm),data,offline);
        RemoteViews view=new RemoteViews(ctx.getPackageName(),R.layout.nutrition);
        view.setImageViewBitmap(R.id.card,bm);
        view.setContentDescription(R.id.card,desc);
        view.setOnClickPendingIntent(R.id.card,tap);
        manager.updateAppWidget(name,view);
    }
}
