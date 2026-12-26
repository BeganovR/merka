package app.merka.bridge;
import android.appwidget.*;
import android.content.*;
import android.graphics.*;
import android.widget.RemoteViews;
import org.json.*;
import java.time.*;

public final class WalkWidget extends AppWidgetProvider {
    @Override public void onUpdate(Context ctx, AppWidgetManager manager,int[] ids){
        ctx.sendBroadcast(new Intent(AppWidgetManager.ACTION_APPWIDGET_UPDATE).setComponent(new ComponentName(ctx,NutritionWidget.class)));
    }
    private static final int MINT=0xff87dfba, WHITE=0xfff5f7fa, MUTED=0xffb7c1cc;
    private static final int BLUE=0xff9cbfeb, TRACK=0xff36414b, BG=0xff191e24;
    private static final int WARNING=0xfff2b866;
    static String number(int n) {
        return n<0?"—":String.format(java.util.Locale.US,"%,d",n).replace(',',' ');
    }
    static void label(Canvas c,Paint p,String text,float x,float y,float size,int color,Paint.Align align,float max) {
        p.setStyle(Paint.Style.FILL); p.setColor(color); p.setTextAlign(align); p.setTextSize(size);
        float width=p.measureText(text);
        if(width>max)p.setTextSize(size*max/width);
        c.drawText(text,x,y,p);
    }
    private static String paint(Canvas c, JSONObject w, boolean offline) throws JSONException {
        Paint p=new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setTypeface(Typeface.create("sans-serif-medium",0));
        p.setColor(BG); c.drawRoundRect(0,0,960,450,50,50,p);
        Paint.Align left=Paint.Align.LEFT,right=Paint.Align.RIGHT,center=Paint.Align.CENTER;
        if(w==null){
            String prompt="Шаги · коснись для обновления";
            label(c,p,prompt,480,239,40,MUTED,center,880);return prompt;
        }
        int minimum=w.optInt("minimum",7000), goal=w.getInt("goal"), today=w.getInt("index");
        if(minimum<=0 || goal<=minimum || today<0 || today>6)throw new JSONException("Invalid step range");
        JSONArray days=w.getJSONArray("days");int n=days.optInt(today,-1);
        boolean fresh=!offline && w.optBoolean("fresh");
        String sync=w.optString("sync","—");
        String status=offline?"Нет обновления":n<0?"Ждём данные":!fresh?"Данные устарели":
                      n<minimum?"До минимума  "+number(minimum-n):n<goal?"До цели  "+number(goal-n):
                      n==goal?"Цель достигнута":"Сверх цели  +"+number(n-goal);
        String time="—".equals(sync)?"Нет синхронизации":(fresh?"Синхр. ":"Данные на ")+sync;
        label(c,p,"ШАГИ СЕГОДНЯ",44,54,27,MUTED,left,400);
        label(c,p,time,916,54,27,fresh?MUTED:WARNING,right,445);
        label(c,p,number(n),40,136,82,WHITE,left,420);
        label(c,p,status,916,125,36,!fresh?WARNING:n>=minimum?MINT:WHITE,right,456);
        float mark=44+872f*minimum/goal, filled=44+872f*Math.max(0,Math.min(n,goal))/goal;
        p.setColor(TRACK);c.drawRoundRect(44,162,916,182,10,10,p);
        if(n>0){p.setColor(n>=minimum?MINT:BLUE);c.drawRoundRect(44,162,filled,182,10,10,p);}
        p.setColor(BG);c.drawRoundRect(mark-7,157,mark+7,187,6,6,p);
        p.setColor(WHITE);c.drawRoundRect(mark-3,156,mark+3,188,3,3,p);
        int minutes=w.optInt("minutes",0);
        if(fresh && n>=0 && minutes>0)label(c,p,"До цели ≈"+minutes+" мин",44,221,28,MUTED,left,290);
        label(c,p,"Минимум "+number(minimum),Math.max(300,Math.min(706,mark)),221,28,MUTED,right,260);
        label(c,p,"Цель "+number(goal),916,221,28,MINT,right,182);
        StringBuilder desc=new StringBuilder(number(n)+" из "+goal+" шагов. Минимум "+minimum+". "+status+". "+time);
        String[] names={"Пн","Вт","Ср","Чт","Пт","Сб","Вс"};
        for(int i=0;i<7;i++){
            int x=105+i*125, count=days.optInt(i,-1), color=count>=minimum?MINT:BLUE;
            if(i==today){p.setColor(0xff293a39);c.drawRoundRect(x-59,241,x+59,433,34,34,p);}
            label(c,p,names[i],x,276,27,i==today?MINT:MUTED,center,106);
            p.setStyle(Paint.Style.STROKE);p.setStrokeWidth(10);p.setStrokeCap(Paint.Cap.ROUND);p.setColor(TRACK);
            c.drawCircle(x,337,43,p);p.setColor(color);
            if(count>0)c.drawArc(x-43,294,x+43,380,-90,360f*Math.min(count,goal)/goal,false,p);
            if(count>=goal){
                p.setStrokeWidth(7);c.drawLine(x-15,337,x-4,348,p);c.drawLine(x-4,348,x+16,326,p);
            }else if(count>=0){
                p.setStyle(Paint.Style.FILL);p.setColor(count>=minimum?BG:MUTED);
                double angle=2*Math.PI*minimum/goal;
                c.drawCircle(x+43*(float)Math.sin(angle),337-43*(float)Math.cos(angle),4,p);
                label(c,p,(count>0 && 100L*count<goal?"<1":Long.toString(100L*count/goal))+"%",x,346,26,WHITE,center,69);
            }
            if(i<=today)label(c,p,number(count),x,418,28,count<0?MUTED:count>=goal?MINT:WHITE,center,111);
            if(i<=today)desc.append(". ").append(names[i]).append(" ").append(count<0?"нет данных":number(count));
        }
        return desc.toString();
    }
    static void draw(Context ctx,JSONObject data,android.app.PendingIntent tap,boolean offline)throws Exception{
        AppWidgetManager manager=AppWidgetManager.getInstance(ctx);
        ComponentName name=new ComponentName(ctx,WalkWidget.class);
        if(manager.getAppWidgetIds(name).length==0)return;
        JSONObject w=data==null?null:data.optJSONObject("walk");
        if(w!=null&&!LocalDate.now(ZoneId.of(data.getString("timezone"))).toString().equals(data.getString("day")))w=null;
        Bitmap bm=Bitmap.createBitmap(960,450,Bitmap.Config.ARGB_8888);
        String desc=paint(new Canvas(bm),w,offline);
        RemoteViews v=new RemoteViews(ctx.getPackageName(),R.layout.nutrition);v.setImageViewBitmap(R.id.card,bm);v.setContentDescription(R.id.card,desc);v.setOnClickPendingIntent(R.id.card,tap);manager.updateAppWidget(name,v);
    }
}
