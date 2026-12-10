package io.motioncamera.phone;

import android.Manifest;
import android.app.*;
import android.content.*;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.ImageFormat;
import android.graphics.SurfaceTexture;
import android.hardware.camera2.*;
import android.hardware.camera2.params.OutputConfiguration;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.*;
import android.os.*;
import android.util.Range;
import android.util.Size;
import android.util.Log;
import android.view.Surface;
import java.io.*;
import java.nio.ByteBuffer;
import java.util.*;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

public final class CameraService extends Service {
    static volatile String status = "Disconnected", zone = "preview", confirmed = "";
    static volatile Bitmap preview;
    static volatile boolean running;
    static volatile CameraControls capabilities;
    static volatile boolean controlsRejected;
    private static volatile PreviewTarget desiredPreview, localPreview;
    private static CameraService activeService;
    private HandlerThread cameraThread;
    private Handler cameraHandler;
    private CameraDevice device;
    private CameraCaptureSession captureSession;
    private PreviewTarget configuredPreview;
    private boolean configuring, previewFailed;
    private Size frameSize;
    private int sessionVersion;
    private Size[] previewSizes;
    private CameraControls.Values controls;
    private Range<Integer> frameRate;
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
    private static final String TAG = "MotionCapture";
    private final ArrayDeque<Config> configs = new ArrayDeque<>();
    private final ArrayDeque<Integer> inputSlots = new ArrayDeque<>();
    private String cameraId;
    private CameraCharacteristics cameraInfo;
    private ImageReader reader;
    private int generation;
    private long previousInputUs;
    private long nextSyncUs;

    static final class Config {
        final String name;
        final Size size;
        final boolean buffered;
        Config(String name, Size size, boolean buffered) {
            this.name=name; this.size=size; this.buffered=buffered;
        }
    }

    static class Chunk {
        final File file;
        final long number, start, end;
        final String zone;
        Chunk(File file, long number, long start, long end, String zone) {
            this.file=file; this.number=number; this.start=start; this.end=end; this.zone=zone;
        }
    }

    @Override public IBinder onBind(Intent i) { return null; }

    static void showPreview(PreviewTarget target) {
        if (desiredPreview == target) return;
        desiredPreview = target;
        if (activeService != null) activeService.cameraHandler.post(activeService::updateCapture);
    }

    static void hidePreview(PreviewTarget target) {
        if (target != null && desiredPreview == target) showPreview(null);
    }

    static boolean showsLocalPreview(PreviewTarget target) {
        return target != null && localPreview == target && target.hasFrame;
    }

    static void previewFrame(PreviewTarget target) {
        if (target != null && localPreview == target && !target.hasFrame && target.texture.getTimestamp() != 0) {
            target.hasFrame = true;
            Log.i(TAG, "Local camera preview displayed");
        }
    }

    static Size localFrameSize(PreviewTarget target) {
        CameraService service = activeService;
        return service != null && showsLocalPreview(target) ? service.frameSize : null;
    }

    static void changeControls(CameraControls.Values values) {
        CameraService service = activeService;
        if (service != null) service.cameraHandler.post(() -> {
            service.controls = values;
            service.updateCapture();
        });
    }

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
        running=true; zone="preview"; confirmed=""; preview=null;
        boolean pairing = Wire.isPairingCode(key);
        status = pairing ? "Pairing with receiver" : "Opening camera";
        capabilities = null;
        controlsRejected = false;
        controls = CameraControls.Values.load(getSharedPreferences("connection", MODE_PRIVATE));
        cameraThread = new HandlerThread("camera-encoder");
        cameraThread.start();
        cameraHandler = new Handler(cameraThread.getLooper());
        activeService = this;
        File[] old = getCacheDir().listFiles((dir, name) -> name.startsWith("capture-") && name.endsWith(".mp4"));
        if (old != null) for (File file : old) file.delete();
        new Thread(() -> connectAndUpload(addr, key, pairing), "camera-uploader").start();
        return START_NOT_STICKY;
    }

    private void connectAndUpload(String address, String credential, boolean pairing) {
        String token = credential;
        if (pairing) {
            try {
                token = Wire.pair(address, credential);
                rememberPairing(address, token);
            } catch (IOException e) {
                int code = e instanceof Wire.HttpError ? ((Wire.HttpError) e).code : 0;
                String message = code == 401 ? "Pairing code is invalid or expired" :
                    code == 429 ? "Too many pairing attempts. Wait and try again." :
                    code == 404 ? "This receiver requires its saved pairing key" : "Could not pair. Check the receiver address.";
                cameraHandler.post(() -> { finish(message); stopServiceOnMainThread(); });
                return;
            }
        }
        cameraHandler.post(() -> {
            if (stopping) return;
            status = "Opening camera";
            try { openCamera(); } catch (Exception e) { finish(e.toString()); }
        });
        upload(new Wire(address, token), address, token, pairing);
    }

    private void rememberPairing(String address, String token) {
        getSharedPreferences("connection", MODE_PRIVATE).edit()
            .putString("pairedEndpoint", address).putString("pairedToken", token).apply();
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
        cameraId = camera;
        cameraInfo = manager.getCameraCharacteristics(camera);
        StreamConfigurationMap map = cameraInfo.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        previewSizes = map.getOutputSizes(SurfaceTexture.class);
        if (Build.VERSION.SDK_INT < 33 && Integer.valueOf(CameraCharacteristics.LENS_FACING_FRONT)
                .equals(cameraInfo.get(CameraCharacteristics.LENS_FACING))) previewSizes = null;
        capabilities = new CameraControls(cameraInfo);
        Range<Integer>[] ranges = cameraInfo.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES);
        if (ranges != null) for (Range<Integer> range : ranges) {
            if (range.contains(15) && (frameRate == null || range.getUpper() < frameRate.getUpper() ||
                    (range.getUpper().equals(frameRate.getUpper()) && range.getLower() > frameRate.getLower()))) {
                frameRate = range;
            }
        }
        MediaCodecInfo[] codecs = new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos();
        for (boolean buffered : new boolean[]{false,true}) {
            Size[] sizes = buffered ? map.getOutputSizes(ImageFormat.YUV_420_888) : map.getOutputSizes(MediaCodec.class);
            if (sizes == null) continue;
            for (int limit : buffered ? new int[]{640} : new int[]{1280,640}) {
                for (MediaCodecInfo enc : codecs) {
                    if (!enc.isEncoder() || !Arrays.asList(enc.getSupportedTypes()).contains("video/avc")) continue;
                    if (Build.VERSION.SDK_INT>=29 && enc.isAlias()) continue;
                    MediaCodecInfo.CodecCapabilities caps=enc.getCapabilitiesForType("video/avc");
                    int color=buffered ? MediaCodecInfo.CodecCapabilities.COLOR_FormatYUV420Flexible :
                        MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface;
                    boolean supported=false;
                    for (int candidate:caps.colorFormats) if (candidate==color) supported=true;
                    if (!supported) continue;
                    Size best=null;
                    for (Size size:sizes) {
                        int w=size.getWidth(), h=size.getHeight();
                        if (w>limit || h>(limit==640?480:720) || !caps.getVideoCapabilities().areSizeAndRateSupported(w,h,15)) continue;
                        if(best==null || w*h>best.getWidth()*best.getHeight()) best=size;
                    }
                    if(best!=null) configs.add(new Config(enc.getName(),best,buffered));
                }
            }
        }
        tryNext("No compatible H.264 configuration");
    }

    private void tryNext(String reason) {
        if (stopping) return;
        generation++;
        releaseCapture();
        if (configs.isEmpty()) { finish(reason); return; }
        Config config=configs.remove();
        int attempt=generation;
        try {
            Log.i(TAG,"Trying " + config.name + " at " + config.size + ", buffered=" + config.buffered);
            frameSize = config.size;
            previewFailed = previewSizes == null || !Arrays.asList(previewSizes).contains(frameSize);
            startEncoder(config);
            connectCamera(attempt);
            cameraHandler.postDelayed(()->{
                if (!stopping && generation==attempt && mux==null) {
                    if (configuredPreview != null && !previewFailed) {
                        fallBackToJpeg("Camera produced no keyframe with local preview");
                        cameraHandler.postDelayed(() -> {
                            if (!stopping && generation==attempt && mux==null) tryNext("Camera produced no keyframe");
                        }, 7000);
                    } else tryNext("Camera produced no keyframe");
                }
            },15000);
        } catch(Exception e) {
            Log.w(TAG,"Encoder setup failed",e);
            cameraHandler.post(()->{if(generation==attempt) tryNext(e.toString());});
        }
    }

    private void startEncoder(Config config) throws IOException {
        Size chosen=config.size;
        MediaFormat f = MediaFormat.createVideoFormat("video/avc", chosen.getWidth(), chosen.getHeight());
        f.setInteger(MediaFormat.KEY_COLOR_FORMAT, config.buffered ? MediaCodecInfo.CodecCapabilities.COLOR_FormatYUV420Flexible :
            MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        f.setInteger(MediaFormat.KEY_BIT_RATE, chosen.getWidth()<=640 ? 800_000 : 2_000_000);
        f.setInteger(MediaFormat.KEY_FRAME_RATE, 15);
        f.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, config.buffered ? 0 : 1);
        if (Build.VERSION.SDK_INT>=29) f.setInteger(MediaFormat.KEY_MAX_B_FRAMES,0);
        codec = MediaCodec.createByCodecName(config.name);
        codec.setCallback(new MediaCodec.Callback() {
            public void onInputBufferAvailable(MediaCodec c, int index) {
                if (codec==c && config.buffered) inputSlots.add(index);
            }
            public void onOutputFormatChanged(MediaCodec c, MediaFormat mf) { if(c==codec) format=mf; }
            public void onError(MediaCodec c, MediaCodec.CodecException e) {
                if(c==codec) { Log.w(TAG,e.getDiagnosticInfo(),e); tryNext(e.toString()); }
            }
            public void onOutputBufferAvailable(MediaCodec c, int index, MediaCodec.BufferInfo bi) {
                if (stopping || c!=codec) return;
                try {
                    if (bi.size > 0 && (bi.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG)==0)
                        encode(c.getOutputBuffer(index), bi);
                    c.releaseOutputBuffer(index, false);
                } catch (Exception e) { finish(e.toString()); }
            }
        }, cameraHandler);
        codec.configure(f, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        if(config.buffered) {
            reader=ImageReader.newInstance(chosen.getWidth(),chosen.getHeight(),ImageFormat.YUV_420_888,3);
            reader.setOnImageAvailableListener(this::feedImage,cameraHandler);
            surface=reader.getSurface();
        } else surface = codec.createInputSurface();
        codec.start();
    }

    private void feedImage(ImageReader source) {
        if (source!=reader || stopping) return;
        try(Image frame=source.acquireLatestImage()) {
            if(frame==null || inputSlots.isEmpty()) return;
            long pts=SystemClock.elapsedRealtimeNanos()/1000;
            if(pts-previousInputUs<60000) return;
            previousInputUs=pts;
            int slot=inputSlots.remove();
            try(Image target=codec.getInputImage(slot)) {
                if(target==null) throw new IllegalStateException("Encoder lacks YUV input image");
                for(int plane=0;plane<3;plane++) {
                    Image.Plane src=frame.getPlanes()[plane], dst=target.getPlanes()[plane];
                    ByteBuffer from=src.getBuffer(), to=dst.getBuffer();
                    int w=frame.getWidth()>>(plane==0?0:1), h=frame.getHeight()>>(plane==0?0:1);
                    int srcStart=from.position(), dstStart=to.position();
                    for(int y=0;y<h;y++) {
                        int a=srcStart+y*src.getRowStride(), b=dstStart+y*dst.getRowStride();
                        if(src.getPixelStride()==1 && dst.getPixelStride()==1) {
                            ByteBuffer row=from.duplicate(); row.position(a);row.limit(a+w);
                            to.position(b);to.put(row);
                        } else for(int x=0;x<w;x++) to.put(b+x*dst.getPixelStride(),from.get(a+x*src.getPixelStride()));
                    }
                }
            }
            codec.queueInputBuffer(slot,0,frame.getWidth()*frame.getHeight()*3/2,pts,0);
        } catch(Exception e) {Log.w(TAG,"YUV input failed",e); tryNext(e.toString());}
    }

    private void connectCamera(int attempt) throws Exception {
        CameraManager manager = getSystemService(CameraManager.class);
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED)
            throw new IOException("Camera permission required");
        manager.openCamera(cameraId, new CameraDevice.StateCallback() {
            public void onOpened(CameraDevice d) {
                if (stopping || generation!=attempt) { d.close(); return; }
                device=d;
                configureCapture(previewFailed ? null : desiredPreview);
            }
            public void onDisconnected(CameraDevice d) { d.close(); if(generation==attempt) finish("Camera disconnected"); }
            public void onError(CameraDevice d, int error) { d.close(); if(generation==attempt) finish("Camera error " + error); }
        }, cameraHandler);
    }

    private void configureCapture(PreviewTarget target) {
        closeCaptureSession();
        configuring = true;
        int version = sessionVersion;
        try {
            if (target != null && target.acquire(frameSize)) configuredPreview = target;
            List<OutputConfiguration> outputs = new ArrayList<>();
            outputs.add(output(surface));
            if (configuredPreview != null) outputs.add(output(configuredPreview.surface));
            device.createCaptureSessionByOutputConfigurations(outputs, new CameraCaptureSession.StateCallback() {
                @Override public void onConfigured(CameraCaptureSession session) {
                    if (stopping || sessionVersion != version) {
                        session.close();
                        return;
                    }
                    captureSession = session;
                    configuring = false;
                    updateCapture();
                    if (status.equals("Opening camera")) status = "Connecting to receiver";
                }

                @Override public void onConfigureFailed(CameraCaptureSession session) {
                    session.close();
                    if (stopping || sessionVersion != version) return;
                    if (configuredPreview != null) fallBackToJpeg("Camera rejected simultaneous preview");
                    else tryNext("Camera configuration failed");
                }
            }, cameraHandler);
        } catch (Exception e) {
            if (target != null) fallBackToJpeg(e.toString());
            else cameraHandler.post(() -> { if (sessionVersion == version) tryNext(e.toString()); });
        }
    }

    private OutputConfiguration output(Surface target) {
        OutputConfiguration config = new OutputConfiguration(target);
        if (Build.VERSION.SDK_INT >= 33) config.setMirrorMode(OutputConfiguration.MIRROR_MODE_NONE);
        return config;
    }

    private void updateCapture() {
        if (stopping || configuring || captureSession == null) return;
        PreviewTarget wanted = previewFailed ? null : desiredPreview;
        if (wanted != null && wanted != configuredPreview) {
            configureCapture(wanted);
            return;
        }
        try {
            repeatCapture(wanted, !controlsRejected);
        } catch (Exception requestError) {
            if (!controlsRejected) {
                try {
                    repeatCapture(wanted, false);
                    controlsRejected = true;
                    Log.w(TAG, "Camera rejected the capture settings", requestError);
                    return;
                } catch (Exception ignored) { }
            }
            if (wanted != null) fallBackToJpeg(requestError.toString());
            else tryNext(requestError.toString());
        }
    }

    private void repeatCapture(PreviewTarget target, boolean applyControls) throws CameraAccessException {
        CaptureRequest.Builder request = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
        request.addTarget(surface);
        if (target != null) request.addTarget(target.surface);
        if (frameRate != null) request.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, frameRate);
        if (CameraControls.contains(cameraInfo.get(CameraCharacteristics.CONTROL_AVAILABLE_VIDEO_STABILIZATION_MODES),
                CameraMetadata.CONTROL_VIDEO_STABILIZATION_MODE_OFF)) {
            request.set(CaptureRequest.CONTROL_VIDEO_STABILIZATION_MODE, CameraMetadata.CONTROL_VIDEO_STABILIZATION_MODE_OFF);
        }
        if (Build.VERSION.SDK_INT >= 31 && CameraControls.contains(
                cameraInfo.get(CameraCharacteristics.SCALER_AVAILABLE_ROTATE_AND_CROP_MODES),
                CameraMetadata.SCALER_ROTATE_AND_CROP_NONE)) {
            request.set(CaptureRequest.SCALER_ROTATE_AND_CROP, CameraMetadata.SCALER_ROTATE_AND_CROP_NONE);
        }
        if (applyControls) capabilities.apply(request, controls);
        boolean newPreview = target != null && target != localPreview;
        if (newPreview) target.hasFrame = false;
        captureSession.setRepeatingRequest(request.build(), null, cameraHandler);
        localPreview = target;
        if (newPreview) {
            int version = sessionVersion;
            cameraHandler.postDelayed(() -> {
                if (!stopping && version == sessionVersion && desiredPreview == target &&
                        localPreview == target && !target.hasFrame) {
                    fallBackToJpeg("Local preview did not receive a camera frame");
                }
            }, 5000);
        }
    }

    private void fallBackToJpeg(String reason) {
        Log.w(TAG, "Using receiver preview: " + reason);
        previewFailed = true;
        configureCapture(null);
    }

    private void closeCaptureSession() {
        sessionVersion++;
        configuring = false;
        localPreview = null;
        if (captureSession != null) { captureSession.close(); captureSession = null; }
        if (configuredPreview != null) { configuredPreview.leaveSession(); configuredPreview = null; }
    }

    private void encode(ByteBuffer bytes, MediaCodec.BufferInfo bi) throws IOException {
        long pts=bi.presentationTimeUs;
        if (mux!=null && (pts<=lastUs || pts-lastUs>2_000_000 || pts-startUs>9_000_000)) {
            Log.w(TAG,"Discontinuous encoder clock: previous=" + lastUs + ", current=" + pts + ", start=" + startUs);
            // Some camera surfaces supply invalid timestamps. Re-acquire through
            // ImageReader so that each new frame uses the phone's monotonic clock.
            if (reader==null) configs.removeIf(config -> !config.buffered);
            final int attempt=generation;
            cameraHandler.post(()->{if(generation==attempt) tryNext("Invalid encoder timestamps");});
            return;
        }
        boolean keyframe=(bi.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME)!=0;
        if (keyframe && (mux==null || pts-startUs>=900_000)) {
            if (initialUs<0) initialUs=pts;
            seal(pts);
            startUs=pts;
            segmentZone=zone;
            writing=File.createTempFile("capture-", ".mp4", getCacheDir());
            mux=new MediaMuxer(writing.getPath(), MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4);
            track=mux.addTrack(format);
            mux.start();
            nextSyncUs=pts+950_000;
        } else if (reader==null && mux!=null && pts>=nextSyncUs) {
            Bundle request=new Bundle();
            request.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME,0);
            codec.setParameters(request);
            nextSyncUs=pts+500_000;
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
        releaseCapture();
        captureDone=true;
    }

    private void releaseCapture() {
        closeCaptureSession();
        if (device!=null) { device.close(); device=null; }
        try { seal(lastUs+66_667); } catch(RuntimeException ignored) {}
        if (codec!=null) {
            try { codec.stop(); } catch(RuntimeException ignored) {}
            codec.release(); codec=null;
        }
        if (reader!=null) { reader.close(); reader=null; }
        else if (surface!=null) surface.release();
        surface=null; format=null; previousInputUs=0; inputSlots.clear();
        if(initialUs>=0) { seq++; initialUs=-1; }
    }

    private void upload(Wire wire, String address, String token, boolean savedPairing) {
        try {
            while (!captureDone || !uploads.isEmpty()) {
                Chunk c=uploads.poll(250, TimeUnit.MILLISECONDS);
                if (c==null) continue;
                try {
                    for (int attempt=0; attempt<2; attempt++) {
                        try {
                            Wire.Reply reply=wire.send(c.number,c.start,c.end,c.zone,c.file);
                            if (!savedPairing) {
                                rememberPairing(address, token);
                                savedPairing = true;
                            }
                            if (showsLocalPreview(localPreview)) {
                                preview = null;
                            } else {
                                Bitmap frame=BitmapFactory.decodeByteArray(reply.preview,0,reply.preview.length);
                                if (frame==null) throw new IOException("Invalid receiver preview");
                                preview = frame;
                            }
                            confirmed = c.zone;
                            if (!stopping) status = reply.status == null ? "Receiver connected" : reply.status;
                            break;
                        } catch(Wire.HttpError e) {
                            Log.w(TAG,"Segment " + c.number + " (" + c.start + ".." + c.end + " us): " + e.getMessage());
                            if (e.code==401) {
                                clearRejectedPairing(address, token);
                                cameraHandler.post(() -> finish("Pairing expired. Enter a new code."));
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
        finally { stopServiceOnMainThread(); }
    }

    private void clearRejectedPairing(String address, String token) {
        SharedPreferences preferences = getSharedPreferences("connection", MODE_PRIVATE);
        if (address.equals(preferences.getString("pairedEndpoint", null)) &&
                token.equals(preferences.getString("pairedToken", null))) {
            preferences.edit().remove("pairedEndpoint").remove("pairedToken").apply();
        }
    }

    private void stopServiceOnMainThread() {
        new Handler(getMainLooper()).post(this::stopSelf);
    }

    @Override public void onDestroy() {
        activeService = null;
        if (cameraHandler!=null) {
            cameraHandler.post(() -> finish(null));
            cameraThread.quitSafely();
        }
        if (wake!=null && wake.isHeld()) wake.release();
        running=false; preview=null; confirmed=""; capabilities = null;
        status=failure==null ? "Disconnected" : failure;
        super.onDestroy();
    }
}
