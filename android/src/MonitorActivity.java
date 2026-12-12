package io.motioncamera.phone;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.content.res.Configuration;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Insets;
import android.graphics.Matrix;
import android.graphics.Paint;
import android.graphics.RectF;
import android.graphics.SurfaceTexture;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.text.InputType;
import android.util.Size;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.TextureView;
import android.view.View;
import android.view.WindowInsets;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.TextView;
import android.widget.Toast;

import java.net.URI;
import java.util.Locale;

public final class MonitorActivity extends Activity {
    private static final int BACKGROUND = 0xfff0f5f3, INK = 0xff16332d, MUTED = 0xff4b6561;
    private static final int TEAL = 0xff087763, LINE = 0xffcbdcd7, PREVIEW_BACKGROUND = 0xff172923;

    private final Handler ui = new Handler(Looper.getMainLooper());
    private final Runnable tick = new Runnable() {
        @Override public void run() {
            refresh();
            ui.postDelayed(this, 250);
        }
    };
    private SharedPreferences settings;
    private EditText address, key;
    private TextView state, previewMode, contrastLabel, focusLabel, limitations;
    private Button connect, apply, whole;
    private SeekBar contrast, focus;
    private CheckBox night, grayscale;
    private FrameLayout previewBox;
    private TextureView texture;
    private ZoneOverlay zoneOverlay;
    private PreviewTarget target;
    private boolean resumed;
    private CameraControls.Values values;
    private final Runnable sendControls = () -> CameraService.changeControls(values);
    private int fittedWidth, fittedHeight;
    private Size fittedSize;

    private int dp(int value) {
        return (int) (getResources().getDisplayMetrics().density * value + .5f);
    }

    @Override public void onCreate(Bundle saved) {
        super.onCreate(saved);
        settings = getSharedPreferences("connection", MODE_PRIVATE);
        migratePairing();
        values = CameraControls.Values.load(settings);
        getWindow().setStatusBarColor(BACKGROUND);
        getWindow().setNavigationBarColor(BACKGROUND);
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
            | View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR);

        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(BACKGROUND);
        scroll.setFillViewport(true);
        if (Build.VERSION.SDK_INT >= 30) scroll.setOnApplyWindowInsetsListener((view, insets) -> {
            Insets bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom);
            return insets;
        });
        LinearLayout body = column();
        body.setPadding(dp(16), dp(11), dp(16), dp(16));
        body.setFocusableInTouchMode(true);
        scroll.addView(body);
        setContentView(scroll);
        body.requestFocus();

        body.addView(label("Motion Camera", 28, INK, true));
        addConnection(body);
        addPreview(body, saved);
        addControls(body);
        refresh();
    }

    private void addConnection(LinearLayout body) {
        LinearLayout panel = panel();
        addWithMargin(body, panel, 9);
        LinearLayout fields = row();
        panel.addView(fields);
        LinearLayout receiverColumn = column(), codeColumn = column();
        addWeighted(fields, receiverColumn, 3, 0);
        addWeighted(fields, codeColumn, 2, 10);
        receiverColumn.addView(label("Linux receiver", 13, MUTED, true));
        codeColumn.addView(label("Pairing code", 13, MUTED, true));
        address = field("Linux receiver", "192.168.1.50:8766",
            InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setText(settings.getString("address", ""));
        key = field("Pairing key", "6-digit code", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        key.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        key.setSaveEnabled(false);
        key.setImeOptions(EditorInfo.IME_ACTION_GO);
        key.setOnEditorActionListener((view, action, event) -> {
            if (action != EditorInfo.IME_ACTION_GO) return false;
            if (!CameraService.running) begin();
            return true;
        });
        receiverColumn.addView(address, new LinearLayout.LayoutParams(-1, dp(44)));
        codeColumn.addView(key, new LinearLayout.LayoutParams(-1, dp(44)));

        LinearLayout connection = row();
        connection.setGravity(Gravity.CENTER_VERTICAL);
        addWithMargin(panel, connection, 7);
        connect = button("Connect camera");
        connection.addView(connect, new LinearLayout.LayoutParams(-2, dp(43)));
        connect.setOnClickListener(view -> {
            if (CameraService.running) stop();
            else begin();
        });
        state = label("Disconnected", 13, MUTED, false);
        state.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        addWeighted(connection, state, 1, 10);
    }

    private void addPreview(LinearLayout body, Bundle saved) {
        previewBox = new FrameLayout(this);
        previewBox.setBackground(shape(PREVIEW_BACKGROUND, 12, PREVIEW_BACKGROUND));
        previewBox.setClipToOutline(true);
        LinearLayout.LayoutParams previewLayout = new LinearLayout.LayoutParams(-1, previewHeight(getResources().getConfiguration()));
        previewLayout.topMargin = dp(12);
        body.addView(previewBox, previewLayout);

        texture = new TextureView(this);
        texture.setOpaque(false);
        texture.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        previewBox.addView(texture, new FrameLayout.LayoutParams(-1, -1));
        String originalZone = settings.getString("zone", "0,0,1,1");
        zoneOverlay = new ZoneOverlay(saved == null ? originalZone : saved.getString("draftZone", originalZone));
        previewBox.addView(zoneOverlay, new FrameLayout.LayoutParams(-1, -1));
        texture.setSurfaceTextureListener(new TextureView.SurfaceTextureListener() {
            @Override public void onSurfaceTextureAvailable(SurfaceTexture surface, int width, int height) {
                target = new PreviewTarget(surface);
                if (resumed) CameraService.showPreview(target);
            }

            @Override public void onSurfaceTextureSizeChanged(SurfaceTexture surface, int width, int height) {
                updatePreview();
            }

            @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture surface) {
                if (target != null && target.texture == surface) {
                    CameraService.hidePreview(target);
                    target.retire();
                    target = null;
                    return false;
                }
                return true;
            }

            @Override public void onSurfaceTextureUpdated(SurfaceTexture surface) {
                if (target != null && !target.hasFrame) {
                    CameraService.previewFrame(target);
                    if (target.hasFrame) refresh();
                }
            }
        });

        previewMode = label("Drag to choose the monitored area. Clips keep the full frame.", 13, MUTED, false);
        addWithMargin(body, previewMode, 7);
        LinearLayout actions = row();
        addWithMargin(body, actions, 4);
        whole = button("Full frame");
        apply = button("Apply & monitor");
        addWeighted(actions, whole, 1, 0);
        addWeighted(actions, apply, 1, 8);
        whole.setOnClickListener(view -> {
            zoneOverlay.rect.set(0, 0, 1, 1);
            zoneOverlay.invalidate();
        });
        apply.setOnClickListener(view -> {
            String area = zoneOverlay.coordinates();
            settings.edit().putString("zone", area).apply();
            CameraService.zone = area;
            refresh();
        });
    }

    private void addControls(LinearLayout body) {
        LinearLayout panel = panel();
        addWithMargin(body, panel, 8);
        panel.addView(label("Camera controls", 15, INK, true));
        LinearLayout sliders = row();
        addWithMargin(panel, sliders, 5);
        LinearLayout contrastColumn = column(), focusColumn = column();
        addWeighted(sliders, contrastColumn, 1, 0);
        addWeighted(sliders, focusColumn, 1, 10);
        contrastLabel = label("Contrast", 12, MUTED, false);
        focusLabel = label("Focus", 12, MUTED, false);
        contrastColumn.addView(contrastLabel);
        focusColumn.addView(focusLabel);
        contrast = slider("Contrast", 4, values.contrast + 2);
        focus = slider("Focus", 100, values.focus);
        contrastColumn.addView(contrast, new LinearLayout.LayoutParams(-1, dp(40)));
        focusColumn.addView(focus, new LinearLayout.LayoutParams(-1, dp(40)));
        LinearLayout switches = row();
        panel.addView(switches);
        night = toggle("Night", values.night);
        grayscale = toggle("Grayscale", values.grayscale);
        addWeighted(switches, night, 1, 0);
        addWeighted(switches, grayscale, 1, 10);
        limitations = label("", 12, MUTED, false);
        panel.addView(limitations);

        SeekBar.OnSeekBarChangeListener listener = new SeekBar.OnSeekBarChangeListener() {
            @Override public void onProgressChanged(SeekBar slider, int progress, boolean fromUser) {
                if (fromUser) adjustControls();
            }
            @Override public void onStartTrackingTouch(SeekBar slider) {}
            @Override public void onStopTrackingTouch(SeekBar slider) {}
        };
        contrast.setOnSeekBarChangeListener(listener);
        focus.setOnSeekBarChangeListener(listener);
        night.setOnCheckedChangeListener((box, checked) -> adjustControls());
        grayscale.setOnCheckedChangeListener((box, checked) -> adjustControls());
    }

    private void adjustControls() {
        values = new CameraControls.Values(contrast.getProgress() - 2, focus.getProgress(),
            night.isChecked(), grayscale.isChecked());
        values.save(settings);
        ui.removeCallbacks(sendControls);
        ui.postDelayed(sendControls, 60);
        updateControls();
    }

    private void updateControls() {
        CameraControls supported = CameraService.capabilities;
        boolean available = supported != null && !CameraService.controlsRejected;
        boolean contrastAvailable = available && supported.contrast;
        boolean nightFocus = available && supported.nightControlsFocus(values);
        boolean focusAvailable = available && supported.focus && !nightFocus;
        contrast.setEnabled(contrastAvailable);
        focus.setEnabled(focusAvailable);
        night.setEnabled(available && supported.night);
        grayscale.setEnabled(available && supported.grayscale);

        String contrastValue = values.contrast == 0 ? "Normal" : String.format(Locale.US, "%+d", values.contrast);
        String focusValue = values.focus == 0 ? "Auto" : values.focus == 1 ? "Far" :
            values.focus == 100 ? "Near" : values.focus + "% near";
        updateLabel(contrastLabel, contrastAvailable ? "Contrast · " + contrastValue : "Contrast");
        updateLabel(focusLabel, focusAvailable ? "Focus · " + focusValue : nightFocus ? "Focus · Night auto" : "Focus");
        StringBuilder note = new StringBuilder();
        if (CameraService.controlsRejected) {
            note.append("The camera rejected the selected settings.");
        } else if (supported != null) {
            if (!supported.contrast) appendNote(note, "No contrast curve");
            if (!supported.focus) appendNote(note, "No manual focus");
            if (!supported.night) appendNote(note, "No night mode");
            if (!supported.grayscale) appendNote(note, "No monochrome effect");
        } else {
            note.append("Available settings appear when the camera opens.");
        }
        updateLabel(limitations, note.toString());
        limitations.setVisibility(note.length() == 0 ? View.GONE : View.VISIBLE);
    }

    private void appendNote(StringBuilder note, String text) {
        if (note.length() > 0) note.append(" · ");
        note.append(text);
    }

    private void migratePairing() {
        String legacy = settings.getString("key", "");
        if (legacy.isEmpty()) return;
        SharedPreferences.Editor migration = settings.edit().remove("key");
        if (!settings.contains("pairedToken")) {
            try {
                migration.putString("pairedEndpoint", endpoint(settings.getString("address", "")));
                migration.putString("pairedToken", legacy);
            } catch (Exception ignored) {}
        }
        migration.apply();
    }

    private static String endpoint(String raw) throws Exception {
        URI uri = new URI(raw.contains("://") ? raw : "http://" + raw);
        if (!"http".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null || uri.getUserInfo() != null ||
                uri.getQuery() != null || uri.getFragment() != null ||
                (uri.getPath() != null && !uri.getPath().isEmpty() && !uri.getPath().equals("/"))) {
            throw new IllegalArgumentException("Invalid receiver address");
        }
        int port = uri.getPort() == -1 ? 8766 : uri.getPort();
        if (port < 1 || port > 65535) throw new IllegalArgumentException("Invalid receiver port");
        return new URI("http", null, uri.getHost().toLowerCase(Locale.US), port, null, null, null).toString();
    }

    private boolean hasSavedPairing(String endpoint) {
        return endpoint.equals(settings.getString("pairedEndpoint", "")) && settings.contains("pairedToken");
    }

    private void begin() {
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, 7);
            return;
        }
        String raw = address.getText().toString().trim();
        String receiver;
        try {
            receiver = endpoint(raw);
        } catch (Exception ignored) {
            address.setError("Use the Linux LAN address and port, for example 192.168.1.50:8766");
            return;
        }
        String credential = key.getText().toString().trim();
        if (credential.isEmpty() && hasSavedPairing(receiver)) {
            credential = settings.getString("pairedToken", "");
        }
        if (credential.isEmpty()) {
            key.setError("Enter the six-digit code shown by the receiver");
            return;
        }
        settings.edit().putString("address", raw).apply();
        startForegroundService(new Intent(this, CameraService.class).putExtra("address", receiver).putExtra("key", credential));
        getSystemService(InputMethodManager.class).hideSoftInputFromWindow(key.getWindowToken(), 0);
        key.setText("");
        key.setError(null);
        address.clearFocus();
        key.clearFocus();
    }

    private void stop() {
        startService(new Intent(this, CameraService.class).setAction("stop"));
    }

    @Override public void onRequestPermissionsResult(int request, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(request, permissions, results);
        if (request != 7) return;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) begin();
        else Toast.makeText(this, "Camera access is required to stream video.", Toast.LENGTH_LONG).show();
    }

    private void refresh() {
        boolean active = CameraService.running;
        String action = active ? "Disconnect camera" : "Connect camera";
        updateLabel(connect, action);
        address.setEnabled(!active);
        key.setEnabled(!active);
        boolean remembered = false;
        try {
            remembered = hasSavedPairing(endpoint(address.getText().toString().trim()));
        } catch (Exception ignored) {}
        String hint = remembered ? "Saved pairing" : "6-digit code";
        if (!hint.contentEquals(key.getHint())) key.setHint(hint);

        boolean hasFrame = updatePreview();
        apply.setEnabled(active && hasFrame);
        whole.setEnabled(apply.isEnabled());
        String status = CameraService.status;
        if (active && !CameraService.zone.equals("preview") && !CameraService.zone.equals(CameraService.confirmed)) {
            status += " · applying zone";
        }
        updateLabel(state, status);
        updateControls();
    }

    private boolean updatePreview() {
        Size localSize = CameraService.localFrameSize(target);
        boolean local = localSize != null;
        Bitmap frame = local ? null : CameraService.preview;
        if (local && (!localSize.equals(fittedSize) || fittedWidth != texture.getWidth() || fittedHeight != texture.getHeight())) {
            fittedWidth = texture.getWidth();
            fittedHeight = texture.getHeight();
            fittedSize = localSize;
            if (fittedWidth > 0 && fittedHeight > 0) {
                float scale = Math.min(fittedWidth / (float) localSize.getWidth(), fittedHeight / (float) localSize.getHeight());
                Matrix transform = new Matrix();
                transform.setScale(scale * localSize.getWidth() / fittedWidth,
                    scale * localSize.getHeight() / fittedHeight, fittedWidth / 2f, fittedHeight / 2f);
                texture.setTransform(transform);
            }
        }
        zoneOverlay.update(frame, localSize, CameraService.running);
        if (previewMode != null) {
            String instructions = "Drag to choose the monitored area. Clips keep the full frame.";
            updateLabel(previewMode, frame != null && !local ? "Receiver preview · " + instructions : instructions);
        }
        return local || frame != null;
    }

    private int previewHeight(Configuration configuration) {
        return dp(Math.max(172, Math.min(260, configuration.screenHeightDp / 3)));
    }

    @Override public void onConfigurationChanged(Configuration configuration) {
        super.onConfigurationChanged(configuration);
        LinearLayout.LayoutParams layout = (LinearLayout.LayoutParams) previewBox.getLayoutParams();
        layout.height = previewHeight(configuration);
        previewBox.setLayoutParams(layout);
    }

    @Override public void onResume() {
        super.onResume();
        resumed = true;
        CameraService.previewVisible = true;
        if (target != null) CameraService.showPreview(target);
        ui.post(tick);
    }

    @Override public void onPause() {
        resumed = false;
        CameraService.previewVisible = false;
        CameraService.preview = null;
        CameraService.hidePreview(target);
        ui.removeCallbacks(tick);
        super.onPause();
    }

    @Override public void onSaveInstanceState(Bundle output) {
        output.putString("draftZone", zoneOverlay.coordinates());
        super.onSaveInstanceState(output);
    }

    private GradientDrawable shape(int color, int radius, int border) {
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(color);
        shape.setCornerRadius(dp(radius));
        if (color != border) shape.setStroke(dp(1), border);
        return shape;
    }

    private LinearLayout panel() {
        LinearLayout panel = column();
        panel.setBackground(shape(0xffffffff, 12, LINE));
        panel.setPadding(dp(12), dp(9), dp(12), dp(8));
        return panel;
    }

    private LinearLayout column() {
        LinearLayout view = new LinearLayout(this);
        view.setOrientation(LinearLayout.VERTICAL);
        return view;
    }

    private LinearLayout row() {
        return new LinearLayout(this);
    }

    private void addWithMargin(LinearLayout parent, View view, int top) {
        LinearLayout.LayoutParams layout = new LinearLayout.LayoutParams(-1, -2);
        layout.topMargin = dp(top);
        parent.addView(view, layout);
    }

    private void addWeighted(LinearLayout parent, View child, float weight, int left) {
        LinearLayout.LayoutParams layout = new LinearLayout.LayoutParams(0, -2, weight);
        layout.setMarginStart(dp(left));
        parent.addView(child, layout);
    }

    private TextView label(String text, int size, int color, boolean strong) {
        TextView view = new TextView(this);
        view.setText(text);
        view.setTextSize(size);
        view.setTextColor(color);
        if (strong) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        return view;
    }

    private void updateLabel(TextView view, String text) {
        if (!text.contentEquals(view.getText())) view.setText(text);
    }

    private EditText field(String description, String hint, int inputType) {
        EditText field = new EditText(this);
        field.setSingleLine();
        field.setContentDescription(description);
        field.setHint(hint);
        field.setInputType(inputType);
        field.setTextSize(15);
        field.setTextColor(INK);
        field.setHintTextColor(MUTED);
        field.setPadding(dp(9), 0, dp(9), 0);
        field.setBackground(shape(BACKGROUND, 7, LINE));
        return field;
    }

    private Button button(String text) {
        boolean primary = !"Full frame".equals(text);
        Button button = new Button(this);
        button.setText(text);
        button.setAllCaps(false);
        button.setTextColor(new ColorStateList(new int[][]{
            new int[]{android.R.attr.state_enabled}, new int[]{}}, new int[]{primary ? 0xffffffff : INK, MUTED}));
        button.setBackgroundTintList(new ColorStateList(new int[][]{
            new int[]{android.R.attr.state_enabled}, new int[]{}}, new int[]{primary ? TEAL : 0xffdae8e3, 0xffdde7e3}));
        return button;
    }

    private SeekBar slider(String name, int maximum, int value) {
        SeekBar slider = new SeekBar(this);
        slider.setContentDescription(name);
        slider.setMax(maximum);
        slider.setProgress(value);
        slider.setProgressTintList(ColorStateList.valueOf(TEAL));
        slider.setThumbTintList(ColorStateList.valueOf(TEAL));
        return slider;
    }

    private CheckBox toggle(String name, boolean checked) {
        CheckBox toggle = new CheckBox(this);
        toggle.setText(name);
        toggle.setTextColor(INK);
        toggle.setMinHeight(dp(36));
        toggle.setChecked(checked);
        return toggle;
    }

    private final class ZoneOverlay extends View {
        final RectF rect = new RectF(0, 0, 1, 1), bounds = new RectF();
        final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.FILTER_BITMAP_FLAG);
        private Bitmap bitmap;
        private Size localSize;
        private boolean active, drawing;
        private float startX, startY;

        ZoneOverlay(String area) {
            super(MonitorActivity.this);
            setContentDescription("Camera preview and detection zone");
            setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_YES);
            String[] coordinates = area.split(",");
            if (coordinates.length == 4) {
                try {
                    float left = Float.parseFloat(coordinates[0]), top = Float.parseFloat(coordinates[1]);
                    float right = Float.parseFloat(coordinates[2]), bottom = Float.parseFloat(coordinates[3]);
                    if (left >= 0 && top >= 0 && right <= 1 && bottom <= 1 && left < right && top < bottom) {
                        rect.set(left, top, right, bottom);
                    }
                } catch (NumberFormatException ignored) {}
            }
        }

        void update(Bitmap next, Size size, boolean running) {
            if (bitmap == next && java.util.Objects.equals(localSize, size) && active == running) return;
            bitmap = next;
            localSize = size;
            active = running;
            invalidate();
        }

        String coordinates() {
            return String.format(Locale.US, "%.5f,%.5f,%.5f,%.5f", rect.left, rect.top, rect.right, rect.bottom);
        }

        @Override protected void onDraw(Canvas canvas) {
            if (localSize == null) canvas.drawColor(PREVIEW_BACKGROUND);
            if (localSize == null && bitmap == null) {
                bounds.setEmpty();
                paint.setStyle(Paint.Style.FILL);
                paint.setColor(0xffe6f5ef);
                paint.setTextSize(dp(15));
                paint.setTextAlign(Paint.Align.CENTER);
                canvas.drawText(active ? "Waiting for camera frames" : "Camera preview",
                    getWidth() / 2f, getHeight() / 2f, paint);
                return;
            }
            int frameWidth = localSize == null ? bitmap.getWidth() : localSize.getWidth();
            int frameHeight = localSize == null ? bitmap.getHeight() : localSize.getHeight();
            float scale = Math.min(getWidth() / (float) frameWidth, getHeight() / (float) frameHeight);
            float width = frameWidth * scale, height = frameHeight * scale;
            bounds.set((getWidth() - width) / 2, (getHeight() - height) / 2,
                (getWidth() + width) / 2, (getHeight() + height) / 2);
            if (bitmap != null) {
                paint.setStyle(Paint.Style.FILL);
                paint.setColor(0xffffffff);
                canvas.drawBitmap(bitmap, null, bounds, paint);
            }
            float left = bounds.left + width * rect.left, top = bounds.top + height * rect.top;
            float right = bounds.left + width * rect.right, bottom = bounds.top + height * rect.bottom;
            paint.setStyle(Paint.Style.STROKE);
            paint.setColor(0xff092b23);
            paint.setStrokeWidth(dp(3));
            canvas.drawRect(left, top, right, bottom, paint);
            paint.setColor(0xff66f2c0);
            paint.setStrokeWidth(dp(1));
            canvas.drawRect(left, top, right, bottom, paint);
        }

        @Override public boolean onTouchEvent(MotionEvent event) {
            if (bounds.isEmpty()) return false;
            float x = Math.max(0, Math.min(1, (event.getX() - bounds.left) / bounds.width()));
            float y = Math.max(0, Math.min(1, (event.getY() - bounds.top) / bounds.height()));
            switch (event.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    if (!bounds.contains(event.getX(), event.getY())) return false;
                    startX = x;
                    startY = y;
                    drawing = true;
                    getParent().requestDisallowInterceptTouchEvent(true);
                    return true;
                case MotionEvent.ACTION_MOVE:
                case MotionEvent.ACTION_UP:
                    if (!drawing) return false;
                    if (Math.abs(x - startX) > .005f && Math.abs(y - startY) > .005f) {
                        rect.set(Math.min(x, startX), Math.min(y, startY), Math.max(x, startX), Math.max(y, startY));
                        invalidate();
                    }
                    if (event.getActionMasked() == MotionEvent.ACTION_UP) {
                        drawing = false;
                        getParent().requestDisallowInterceptTouchEvent(false);
                        performClick();
                    }
                    return true;
                case MotionEvent.ACTION_CANCEL:
                    drawing = false;
                    getParent().requestDisallowInterceptTouchEvent(false);
                    return true;
                default:
                    return false;
            }
        }

        @Override public boolean performClick() {
            super.performClick();
            return true;
        }
    }
}
