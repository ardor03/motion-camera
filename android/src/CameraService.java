package io.motioncamera.phone;

import android.Manifest;
import android.app.*;
import android.content.*;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.hardware.camera2.*;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.*;
import android.os.*;
import android.util.Range;
import android.util.Size;
import android.view.Surface;
import java.io.*;
import java.nio.ByteBuffer;
import java.util.Collections;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

public final class CameraService extends Service {
    static volatile String status = "Disconnected", zone = "preview", confirmed = "";
    static volatile Bitmap preview;
    static volatile boolean running;
    private HandlerThread cameraThread;
    private Handler cameraHandler;
    private CameraDevice device;
    private MediaCodec codec;
    private MediaFormat format;
    private Surface surface;
    private MediaMuxer mux;
    private File writing;
    private String segmentZone;
    private int track;
    private long initialUs = -1, startUs, lastUs, seq;
    private final ArrayBlockingQueue<Chunk> uploads = new ArrayBlockingQueue<>(3);
    private volatile boolean captureDone, stopping;
    private String failure;
    private PowerManager.WakeLock wake;

    static class Chunk {
        final File file;
        final long number, start, end;
        final String zone;
        Chunk(File file, long number, long start, long end, String zone) {
            this.file=file; this.number=number; this.start=start; this.end=end; this.zone=zone;
        }
    }

    @Override public IBinder onBind(Intent i) { return null; }

    @Override public int onStartCommand(Intent i, int flags, int id) {
        if (i == null || "stop".equals(i.getAction())) {
            if (running) cameraHandler.post(() -> finish(null)); else stopSelf();
            return START_NOT_STICKY;
        }
        if (running) return START_NOT_STICKY;
        String addr = i.getStringExtra("address"), key = i.getStringExtra("key");
        if (addr == null || key == null) { stopSelf(); return START_NOT_STICKY; }
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel("camera", "Camera monitoring", NotificationManager.IMPORTANCE_LOW));
        PendingIntent show = PendingIntent.getActivity(this, 0, new Intent(this, MonitorActivity.class), PendingIntent.FLAG_IMMUTABLE);
        PendingIntent stop = PendingIntent.getService(this, 1, new Intent(this, CameraService.class).setAction("stop"), PendingIntent.FLAG_IMMUTABLE);
        startForeground(1, new Notification.Builder(this, "camera").setContentTitle("Motion Camera is active")
            .setContentText("Tap to view the camera or change the monitored zone.")
            .setSmallIcon(android.R.drawable.ic_menu_camera).setContentIntent(show).setOngoing(true)
            .addAction(new Notification.Action.Builder(null, "Stop", stop).build()).build());
        wake = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "MotionCamera:Capture");
        wake.acquire();
        running=true; zone="preview"; confirmed=""; preview=null; status="Opening camera";
        cameraThread = new HandlerThread("camera-encoder");
        cameraThread.start();
        cameraHandler = new Handler(cameraThread.getLooper());
        File[] old = getCacheDir().listFiles((dir, name) -> name.startsWith("capture-") && name.endsWith(".mp4"));
        if (old != null) for (File file : old) file.delete();
        new Thread(() -> upload(new Wire(addr, key)), "camera-uploader").start();
        cameraHandler.post(() -> { try { openCamera(); } catch (Exception e) { finish(e.toString()); } });
        return START_NOT_STICKY;
    }

    private void openCamera() throws Exception {
        CameraManager manager = getSystemService(CameraManager.class);
        String camera = null;
        for (String id : manager.getCameraIdList()) {
            CameraCharacteristics info = manager.getCameraCharacteristics(id);
            if (camera == null) camera = id;
            if (Integer.valueOf(CameraCharacteristics.LENS_FACING_BACK).equals(info.get(CameraCharacteristics.LENS_FACING))) {
                camera = id; break;
            }
        }
        if (camera == null) throw new IOException("No camera available");
        CameraCharacteristics info = manager.getCameraCharacteristics(camera);
        StreamConfigurationMap map = info.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        Size chosen = null;
        for (Size s : map.getOutputSizes(MediaCodec.class)) {
            if (s.getWidth() <= 1280 && s.getHeight() <= 720 && (chosen == null ||
                s.getWidth()*s.getHeight() > chosen.getWidth()*chosen.getHeight())) chosen = s;
        }
        if (chosen == null) throw new IOException("Camera has no supported video size up to 720p");
        MediaFormat f = MediaFormat.createVideoFormat("video/avc", chosen.getWidth(), chosen.getHeight());
        f.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        f.setInteger(MediaFormat.KEY_BIT_RATE, 2_000_000);
        f.setInteger(MediaFormat.KEY_FRAME_RATE, 15);
        f.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
        f.setInteger(MediaFormat.KEY_PROFILE, MediaCodecInfo.CodecProfileLevel.AVCProfileBaseline);
        codec = MediaCodec.createEncoderByType("video/avc");
        codec.setCallback(new MediaCodec.Callback() {
            public void onInputBufferAvailable(MediaCodec c, int index) {}
            public void onOutputFormatChanged(MediaCodec c, MediaFormat mf) { format=mf; }
            public void onError(MediaCodec c, MediaCodec.CodecException e) { finish(e.toString()); }
            public void onOutputBufferAvailable(MediaCodec c, int index, MediaCodec.BufferInfo bi) {
                if (stopping) return;
                try {
                    if (bi.size > 0 && (bi.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG)==0)
                        encode(c.getOutputBuffer(index), bi);
                    c.releaseOutputBuffer(index, false);
                } catch (Exception e) { finish(e.toString()); }
            }
        }, cameraHandler);
        codec.configure(f, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        surface = codec.createInputSurface();
        codec.start();
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED)
            throw new IOException("Camera permission required");
        manager.openCamera(camera, new CameraDevice.StateCallback() {
            public void onOpened(CameraDevice d) {
                if (stopping) { d.close(); return; }
                device=d;
                try {
                    d.createCaptureSession(Collections.singletonList(surface), new CameraCaptureSession.StateCallback() {
                        public void onConfigured(CameraCaptureSession session) {
                            if (stopping) { session.close(); return; }
                            try {
                                CaptureRequest.Builder req=d.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
                                req.addTarget(surface);
                                Range<Integer>[] ranges=info.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES);
                                Range<Integer> best=null;
                                if (ranges!=null) for (Range<Integer> range:ranges)
                                    if (range.contains(15) && (best==null || range.getUpper()<best.getUpper() ||
                                        (range.getUpper().equals(best.getUpper()) && range.getLower()>best.getLower()))) best=range;
                                if (best!=null) req.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE,best);
                                session.setRepeatingRequest(req.build(), null, cameraHandler);
                                status="Connecting to receiver";
                            } catch(Exception e) { finish(e.toString()); }
                        }
                        public void onConfigureFailed(CameraCaptureSession s) { finish("Camera configuration failed"); }
                    }, cameraHandler);
                } catch(Exception e) { finish(e.toString()); }
            }
            public void onDisconnected(CameraDevice d) { d.close(); finish("Camera disconnected"); }
            public void onError(CameraDevice d, int error) { d.close(); finish("Camera error " + error); }
        }, cameraHandler);
    }

    private void encode(ByteBuffer bytes, MediaCodec.BufferInfo bi) throws IOException {
        long pts=bi.presentationTimeUs;
        if ((bi.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME)!=0) {
            if (initialUs<0) initialUs=pts;
            seal(pts);
            startUs=pts;
            segmentZone=zone;
            writing=File.createTempFile("capture-", ".mp4", getCacheDir());
            mux=new MediaMuxer(writing.getPath(), MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            track=mux.addTrack(format);
            mux.start();
        }
        if (mux!=null) {
            MediaCodec.BufferInfo local=new MediaCodec.BufferInfo();
            local.set(bi.offset, bi.size, pts-startUs, bi.flags);
            mux.writeSampleData(track, bytes, local);
            lastUs=pts;
        }
    }

    private void seal(long endUs) {
        if (mux==null) return;
        MediaMuxer current=mux; mux=null;
        try { current.stop(); } finally { current.release(); }
        Chunk chunk=new Chunk(writing, seq++, startUs-initialUs, endUs-initialUs, segmentZone);
        while (!uploads.offer(chunk)) {
            Chunk old=uploads.poll();
            if (old!=null) old.file.delete();
        }
    }

    private void finish(String error) {
        if (stopping) return;
        stopping=true; failure=error; status=error==null ? "Finishing recording" : error;
        if (device!=null) device.close();
        try { seal(lastUs+66_667); } catch(RuntimeException ignored) {}
        if (codec!=null) {
            try { codec.stop(); } catch(RuntimeException ignored) {}
            codec.release();
        }
        if (surface!=null) surface.release();
        captureDone=true;
    }

    private void upload(Wire wire) {
        try {
            while (!captureDone || !uploads.isEmpty()) {
                Chunk c=uploads.poll(250, TimeUnit.MILLISECONDS);
                if (c==null) continue;
                try {
                    for (int attempt=0; attempt<2; attempt++) {
                        try {
                            Wire.Reply reply=wire.send(c.number,c.start,c.end,c.zone,c.file);
                            Bitmap frame=BitmapFactory.decodeByteArray(reply.preview,0,reply.preview.length);
                            if (frame==null) throw new IOException("Invalid receiver preview");
                            preview=frame; confirmed=c.zone; status=reply.status;
                            break;
                        } catch(Wire.HttpError e) {
                            if (e.code==401) {
                                cameraHandler.post(() -> finish("Pairing key rejected"));
                                break;
                            }
                            status=e.getMessage(); break;
                        } catch(IOException e) {
                            status="Reconnecting: " + e.getMessage();
                            if (captureDone || !uploads.isEmpty()) break;
                        }
                    }
                } finally { c.file.delete(); }
            }
            try { wire.end(); } catch(IOException ignored) {}
        } catch(InterruptedException e) { Thread.currentThread().interrupt(); }
        finally { new Handler(getMainLooper()).post(this::stopSelf); }
    }

    @Override public void onDestroy() {
        if (cameraHandler!=null) {
            cameraHandler.post(() -> finish(null));
            cameraThread.quitSafely();
        }
        if (wake!=null && wake.isHeld()) wake.release();
        running=false; preview=null; confirmed=""; status=failure==null ? "Disconnected" : failure;
        super.onDestroy();
    }
}
