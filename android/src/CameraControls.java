package io.motioncamera.phone;

import android.content.SharedPreferences;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraMetadata;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.TonemapCurve;
import android.os.Build;

import java.util.List;

final class CameraControls {
    static final class Values {
        final int contrast, focus;
        final boolean night, grayscale;

        Values(int contrast, int focus, boolean night, boolean grayscale) {
            this.contrast = Math.max(-2, Math.min(2, contrast));
            this.focus = Math.max(0, Math.min(100, focus));
            this.night = night;
            this.grayscale = grayscale;
        }

        static Values load(SharedPreferences preferences) {
            return new Values(preferences.getInt("contrast", 0), preferences.getInt("focus", 0),
                preferences.getBoolean("night", false), preferences.getBoolean("grayscale", false));
        }

        void save(SharedPreferences preferences) {
            preferences.edit().putInt("contrast", contrast).putInt("focus", focus)
                .putBoolean("night", night).putBoolean("grayscale", grayscale).apply();
        }
    }

    final boolean contrast, focus, night, grayscale, lowLightBoost;
    private final float nearestFocus;

    CameraControls(CameraCharacteristics info) {
        List<CaptureRequest.Key<?>> keys = info.getAvailableCaptureRequestKeys();
        Integer curvePoints = info.get(CameraCharacteristics.TONEMAP_MAX_CURVE_POINTS);
        contrast = keys.contains(CaptureRequest.TONEMAP_CURVE) && curvePoints != null && curvePoints >= 5 &&
            contains(info.get(CameraCharacteristics.TONEMAP_AVAILABLE_TONE_MAP_MODES), CameraMetadata.TONEMAP_MODE_CONTRAST_CURVE);
        Float distance = info.get(CameraCharacteristics.LENS_INFO_MINIMUM_FOCUS_DISTANCE);
        nearestFocus = distance == null ? 0 : distance;
        focus = nearestFocus > 0 && keys.contains(CaptureRequest.LENS_FOCUS_DISTANCE) &&
            contains(info.get(CameraCharacteristics.CONTROL_AF_AVAILABLE_MODES), CameraMetadata.CONTROL_AF_MODE_OFF);
        lowLightBoost = Build.VERSION.SDK_INT >= 35 && contains(info.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_MODES),
            CameraMetadata.CONTROL_AE_MODE_ON_LOW_LIGHT_BOOST_BRIGHTNESS_PRIORITY);
        night = lowLightBoost || contains(info.get(CameraCharacteristics.CONTROL_AVAILABLE_SCENE_MODES),
            CameraMetadata.CONTROL_SCENE_MODE_NIGHT);
        grayscale = contains(info.get(CameraCharacteristics.CONTROL_AVAILABLE_EFFECTS), CameraMetadata.CONTROL_EFFECT_MODE_MONO);
    }

    static boolean contains(int[] modes, int mode) {
        if (modes != null) for (int item : modes) if (item == mode) return true;
        return false;
    }

    boolean nightControlsFocus(Values values) {
        return values.night && night && !lowLightBoost;
    }

    void apply(CaptureRequest.Builder request, Values values) {
        if (contrast && values.contrast != 0) {
            float adjustment = values.contrast * .065f;
            float[] curve = {0, 0, .25f, .25f - adjustment, .5f, .5f, .75f, .75f + adjustment, 1, 1};
            request.set(CaptureRequest.TONEMAP_MODE, CameraMetadata.TONEMAP_MODE_CONTRAST_CURVE);
            request.set(CaptureRequest.TONEMAP_CURVE, new TonemapCurve(curve, curve, curve));
        }
        if (night && values.night) {
            if (lowLightBoost) {
                request.set(CaptureRequest.CONTROL_MODE, CameraMetadata.CONTROL_MODE_AUTO);
                request.set(CaptureRequest.CONTROL_AE_MODE, CameraMetadata.CONTROL_AE_MODE_ON_LOW_LIGHT_BOOST_BRIGHTNESS_PRIORITY);
            } else {
                request.set(CaptureRequest.CONTROL_MODE, CameraMetadata.CONTROL_MODE_USE_SCENE_MODE);
                request.set(CaptureRequest.CONTROL_SCENE_MODE, CameraMetadata.CONTROL_SCENE_MODE_NIGHT);
            }
        }
        if (focus && values.focus > 0 && !nightControlsFocus(values)) {
            request.set(CaptureRequest.CONTROL_AF_MODE, CameraMetadata.CONTROL_AF_MODE_OFF);
            request.set(CaptureRequest.LENS_FOCUS_DISTANCE, nearestFocus * (values.focus - 1) / 99f);
        }
        if (grayscale && values.grayscale) {
            request.set(CaptureRequest.CONTROL_EFFECT_MODE, CameraMetadata.CONTROL_EFFECT_MODE_MONO);
        }
    }
}
