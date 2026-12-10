package io.motioncamera.phone;

import android.graphics.SurfaceTexture;
import android.util.Size;
import android.view.Surface;

final class PreviewTarget {
    final SurfaceTexture texture;
    final Surface surface;
    volatile boolean hasFrame;
    private boolean retired, inUse;

    PreviewTarget(SurfaceTexture texture) {
        this.texture = texture;
        surface = new Surface(texture);
    }

    synchronized boolean acquire(Size size) {
        if (retired) return false;
        texture.setDefaultBufferSize(size.getWidth(), size.getHeight());
        hasFrame = false;
        inUse = true;
        return true;
    }

    synchronized void leaveSession() {
        inUse = false;
        if (retired) release();
    }

    // Keep the SurfaceTexture alive until the camera has removed it from its session.
    synchronized void retire() {
        retired = true;
        if (!inUse) release();
    }

    private void release() {
        surface.release();
        texture.release();
    }
}
