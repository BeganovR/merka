package app.merka.bridge;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.util.AtomicFile;
import org.json.JSONArray;
import org.json.JSONObject;
import javax.net.ssl.HttpsURLConnection;
import java.io.File;
import java.io.FileOutputStream;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public final class DeliveryJob extends JobService {
    private static final Object LOCK = new Object();
    private static final int JOB_ID = 701;
    private final ExecutorService executor = Executors.newSingleThreadExecutor();

    static JSONArray readQueue(Context c) throws Exception {
        AtomicFile file = new AtomicFile(new File(c.getFilesDir(), "pending.json"));
        try (java.io.FileInputStream input = file.openRead(); java.io.ByteArrayOutputStream data = new java.io.ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192]; int n;
            while ((n = input.read(buffer)) != -1) {
                if (data.size() + n > 1_048_576) throw new java.io.IOException("Queue size limit");
                data.write(buffer, 0, n);
            }
            return new JSONArray(data.toString("UTF-8"));
        } catch (java.io.FileNotFoundException e) { return new JSONArray(); }
    }

    static void writeQueue(Context c, JSONArray queue) throws Exception {
        AtomicFile file = new AtomicFile(new File(c.getFilesDir(), "pending.json"));
        FileOutputStream out = file.startWrite();
        try { out.write(queue.toString().getBytes(StandardCharsets.UTF_8)); file.finishWrite(out); }
        catch (Exception e) { file.failWrite(out); throw e; }
    }

    static void enqueue(Context c, JSONObject payload) throws Exception {
        synchronized (LOCK) {
            String id = payload.getString("event_id");
            if (id.equals(c.getSharedPreferences("status", MODE_PRIVATE).getString("last_event_id", ""))) return;
            JSONArray queue = readQueue(c);
            for (int i = 0; i < queue.length(); i++) if (id.equals(queue.getJSONObject(i).getString("event_id"))) return;
            queue.put(payload);
            writeQueue(c, queue);
            c.getSharedPreferences("status", MODE_PRIVATE).edit().putString("last_event_id", id).apply();
        }
        schedule(c);
    }

    static void schedule(Context c) {
        try {
            synchronized (LOCK) { if (readQueue(c).length() == 0) return; }
            JobInfo info = new JobInfo.Builder(JOB_ID, new ComponentName(c, DeliveryJob.class))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).setPersisted(true)
                .setBackoffCriteria(30_000, JobInfo.BACKOFF_POLICY_EXPONENTIAL).build();
            c.getSystemService(JobScheduler.class).schedule(info);
        } catch (Exception ignored) { }
    }

    @Override public boolean onStartJob(JobParameters parameters) {
        executor.execute(() -> { boolean retry = !deliver(); jobFinished(parameters, retry); });
        return true;
    }

    private boolean deliver() {
        try {
            JSONObject config = new JSONObject(new String(Files.readAllBytes(new File(getFilesDir(), "config.json").toPath()), StandardCharsets.UTF_8));
            URL url = new URL(config.getString("endpoint"));
            if (!"https".equals(url.getProtocol()) || url.getQuery() != null || url.getUserInfo() != null) return false;
            while (true) {
                JSONObject payload;
                synchronized (LOCK) { JSONArray queue = readQueue(this); if (queue.length() == 0) return true; payload = queue.getJSONObject(0); }
                HttpsURLConnection conn = (HttpsURLConnection) url.openConnection();
                int code;
                try {
                    conn.setConnectTimeout(15_000); conn.setReadTimeout(15_000); conn.setInstanceFollowRedirects(false);
                    conn.setRequestMethod("POST"); conn.setDoOutput(true);
                    conn.setRequestProperty("Content-Type", "application/json");
                    conn.setRequestProperty("Authorization", "Bearer " + config.getString("token"));
                    byte[] data = payload.toString().getBytes(StandardCharsets.UTF_8);
                    conn.setFixedLengthStreamingMode(data.length);
                    try (java.io.OutputStream out = conn.getOutputStream()) { out.write(data); }
                    code = conn.getResponseCode();
                } finally { conn.disconnect(); }
                getSharedPreferences("status", MODE_PRIVATE).edit().putInt("last_http_status", code).putLong("last_delivery", System.currentTimeMillis()).apply();
                if ((code < 200 || code >= 300) && code != 400 && code != 409 && code != 422) return false;
                synchronized (LOCK) {
                    JSONArray queue = readQueue(this), rest = new JSONArray();
                    String deliveredId = payload.getString("event_id");
                    if (code == 400 || code == 409 || code == 422) {
                        JSONObject rejected = new JSONObject().put("payload", payload)
                            .put("http_status", code).put("received_at", System.currentTimeMillis());
                        if (!getSharedPreferences("rejected_events", MODE_PRIVATE).edit()
                                .putString(deliveredId, rejected.toString()).commit()) return false;
                    }
                    for (int i = 0; i < queue.length(); i++) {
                        JSONObject item = queue.getJSONObject(i);
                        if (!deliveredId.equals(item.getString("event_id"))) rest.put(item);
                    }
                    writeQueue(this, rest);
                }
            }
        } catch (Exception ignored) { return false; }
    }

    @Override public boolean onStopJob(JobParameters parameters) { return true; }
    @Override public void onDestroy() { executor.shutdown(); super.onDestroy(); }
}
