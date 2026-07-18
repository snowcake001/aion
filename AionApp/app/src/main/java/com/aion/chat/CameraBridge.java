package com.aion.chat;

import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.ImageFormat;
import android.graphics.Matrix;
import android.graphics.Rect;
import android.graphics.YuvImage;
import android.hardware.Camera;
import android.util.Base64;
import android.webkit.JavascriptInterface;
import android.webkit.WebView;
import android.widget.Toast;

import java.io.ByteArrayOutputStream;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * 原生摄像头桥接 — 绕过 WebView getUserMedia 的 HTTPS 限制
 *
 * 优化要点：
 * 1. setPreviewCallbackWithBuffer 避免每帧 GC
 * 2. NV21 纯字节数组旋转（不经过 Bitmap），Java 端输出已旋转的竖屏 JPEG
 * 3. 后台线程编码，不阻塞摄像头回调
 * 4. capture() 仅截图时调用，用高质量 JPEG
 *
 * 前端调用: window.AionCamera.start/stop/flip/getFrame/capture/isRunning/getFacing
 * 前端无需做 CSS rotation — Java 端已旋转好
 */
@SuppressWarnings("deprecation")
public class CameraBridge {

    private final WebView webView;
    private Camera camera;
    private volatile boolean running = false;
    private int facing;
    private int sensorRotation;
    private int previewWidth, previewHeight;
    private volatile String lastFrameB64 = null;
    private volatile byte[] lastRotatedNv21 = null; // 旋转后的 NV21（用于截图）
    private int rotatedWidth, rotatedHeight;         // 旋转后的尺寸
    private long lastFrameTime = 0;
    private static final long FRAME_INTERVAL_MS = 66; // ~15fps

    private final ExecutorService encodeThread = Executors.newSingleThreadExecutor();
    private volatile boolean encoding = false;

    // 可复用缓冲区
    private byte[] rotateBuf;
    private byte[] inputBuf;  // 专用输入缓冲区，不与 lastRotatedNv21 共用
    private android.graphics.SurfaceTexture surfaceTexture; // 保持引用以便释放

    // 视频录制桥接 — 录制时同步推送帧
    private volatile VideoBridge videoBridge;

    public CameraBridge(WebView webView) {
        this.webView = webView;
    }

    /** 设置视频录制桥接，录制时自动推送预览帧 */
    public void setVideoBridge(VideoBridge vb) {
        this.videoBridge = vb;
    }

    /** 返回当前旋转后的画面尺寸 [width, height]，供 VideoBridge 初始化编码器 */
    @JavascriptInterface
    public int getRotatedWidth() { return rotatedWidth; }

    @JavascriptInterface
    public int getRotatedHeight() { return rotatedHeight; }

    /** 显示 Toast 提示（在主线程） */
    private void showToast(final String msg) {
        if (webView == null) return;
        webView.post(() -> {
            try {
                Toast.makeText(webView.getContext(), msg, Toast.LENGTH_LONG).show();
            } catch (Exception e) {
            showToast("启动预览失败: " + e.getMessage());
            showToast("打开摄像头失败: " + e.getMessage());
                android.util.Log.e("CameraBridge", "showToast failed: " + e.getMessage());
            }
        });
    }

    @JavascriptInterface
    public boolean start(String facingStr) {
        if (running) stop();

        facing = "user".equals(facingStr)
                ? Camera.CameraInfo.CAMERA_FACING_FRONT
                : Camera.CameraInfo.CAMERA_FACING_BACK;

        int camId = findCameraId(facing);
        if (camId < 0) {
            showToast("未找到摄像头 (facing=" + facingStr + ")");
            showToast("未找到摄像头 (facing=" + facingStr + ")");
            android.util.Log.e("CameraBridge", "findCameraId failed for facing=" + facingStr);
            return false;
        }

        try {
            camera = Camera.open(camId);
        } catch (Exception e) {
            showToast("启动预览失败: " + e.getMessage());
            showToast("打开摄像头失败: " + e.getMessage());
            showToast("打开摄像头失败: " + e.getMessage());
            android.util.Log.e("CameraBridge", "Camera.open failed for camId=" + camId, e);
            return false;
        }

        Camera.CameraInfo info = new Camera.CameraInfo();
        Camera.getCameraInfo(camId, info);
        sensorRotation = info.orientation;

        Camera.Parameters params = camera.getParameters();

        // 选择接近 640×480 的预览尺寸（清晰度和性能平衡）
        Camera.Size best = null;
        int target = 640 * 480;
        for (Camera.Size s : params.getSupportedPreviewSizes()) {
            if (best == null
                    || Math.abs(s.width * s.height - target) < Math.abs(best.width * best.height - target))
                best = s;
        }
        previewWidth = best != null ? best.width : 640;
        previewHeight = best != null ? best.height : 480;
        params.setPreviewSize(previewWidth, previewHeight);
        params.setPreviewFormat(ImageFormat.NV21);

        // 连续自动对焦
        for (String mode : params.getSupportedFocusModes()) {
            if (Camera.Parameters.FOCUS_MODE_CONTINUOUS_VIDEO.equals(mode)) {
                params.setFocusMode(mode);
                break;
            }
        }

        try { camera.setParameters(params); }
        catch (Exception e) {
            android.util.Log.w("CameraBridge", "setParameters fail", e);
            // 这里不弹窗，因为一般不影响预览
        }

        // 计算旋转后尺寸
        if (sensorRotation == 90 || sensorRotation == 270) {
            rotatedWidth = previewHeight;
            rotatedHeight = previewWidth;
        } else {
            rotatedWidth = previewWidth;
            rotatedHeight = previewHeight;
        }

        // 分配可复用缓冲区
        int bufSize = previewWidth * previewHeight * 3 / 2;
        rotateBuf = new byte[bufSize];
        inputBuf = new byte[bufSize];
        encoding = false;

        // 使用 buffer 回调避免 GC 导致的冻结
        camera.addCallbackBuffer(new byte[bufSize]);
        camera.addCallbackBuffer(new byte[bufSize]);
        camera.addCallbackBuffer(new byte[bufSize]);

        camera.setPreviewCallbackWithBuffer((data, cam) -> {
            if (!running || data == null) {
                if (data != null && cam != null) cam.addCallbackBuffer(data);
                return;
            }

            long now = System.currentTimeMillis();
            if (now - lastFrameTime < FRAME_INTERVAL_MS || encoding) {
                cam.addCallbackBuffer(data);
                return;
            }
            lastFrameTime = now;

            // 复制数据到专用输入缓冲区后立即归还 camera buffer
            System.arraycopy(data, 0, inputBuf, 0, data.length);
            cam.addCallbackBuffer(data);

            // 后台线程做旋转 + JPEG 编码
            encoding = true;
            encodeThread.execute(() -> {
                try {
                    processFrame(inputBuf);
                } finally {
                    encoding = false;
                }
            });
        });

        try {
            // 释放旧的 SurfaceTexture
            if (surfaceTexture != null) {
                surfaceTexture.release();
            }
            surfaceTexture = new android.graphics.SurfaceTexture(0);
            surfaceTexture.setDefaultBufferSize(1, 1); // 最小化内部缓冲区防止积压卡死
            camera.setPreviewTexture(surfaceTexture);
            camera.startPreview();
        } catch (Exception e) {
            showToast("启动预览失败: " + e.getMessage());
            showToast("打开摄像头失败: " + e.getMessage());
            android.util.Log.e("CameraBridge", "startPreview failed", e);
            showToast("启动预览失败: " + e.getMessage());
            camera.release();
            camera = null;
            return false;
        }

        running = true;
        android.util.Log.i("CameraBridge", "Started: " + facingStr + " " +
                previewWidth + "x" + previewHeight + " rot=" + sensorRotation);
        return true;
    }

    @JavascriptInterface
    public void stop() {
        running = false;
        encoding = false;
        if (camera != null) {
            try { camera.setPreviewCallbackWithBuffer(null); } catch (Exception ignored) {}
            try { camera.stopPreview(); } catch (Exception ignored) {}
            try { camera.release(); } catch (Exception ignored) {}
            camera = null;
        }
        if (surfaceTexture != null) {
            try { surfaceTexture.release(); } catch (Exception ignored) {}
            surfaceTexture = null;
        }
        lastFrameB64 = null;
        lastRotatedNv21 = null;
    }

    @JavascriptInterface
    public boolean flip() {
        return start(facing == Camera.CameraInfo.CAMERA_FACING_FRONT ? "environment" : "user");
    }

    /** 返回最近一帧的 base64 JPEG（已旋转为竖屏，前端直接显示） */
    @JavascriptInterface
    public String getFrame() {
        return lastFrameB64;
    }

    /** 截图：高质量 JPEG（已旋转，前置已镜像翻转） */
    @JavascriptInterface
    public String capture() {
        byte[] nv21 = lastRotatedNv21;
        if (nv21 == null) return null;

        int w = rotatedWidth;
        int h = rotatedHeight;

        // 前置水平镜像翻转
        if (facing == Camera.CameraInfo.CAMERA_FACING_FRONT) {
            nv21 = mirrorNv21(nv21, w, h);
        }

        YuvImage yuv = new YuvImage(nv21, ImageFormat.NV21, w, h, null);
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        yuv.compressToJpeg(new Rect(0, 0, w, h), 85, out);
        return Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP);
    }

    /** 获取当前是否正在运行 */
    @JavascriptInterface
    public boolean isRunning() {
        return running;
    }

    /** 获取当前 facing: 'user' 或 'environment' */
    @JavascriptInterface
    public String getFacing() {
        return facing == Camera.CameraInfo.CAMERA_FACING_FRONT ? "user" : "environment";
    }

    private int findCameraId(int targetFacing) {
        for (int i = 0; i < Camera.getNumberOfCameras(); i++) {
            Camera.CameraInfo info = new Camera.CameraInfo();
            Camera.getCameraInfo(i, info);
            if (info.facing == targetFacing) return i;
        }
        return -1;
    }

    private void processFrame(byte[] nv21) {
        // 旋转 NV21 图像
        byte[] rotated = rotateNv21(nv21, previewWidth, previewHeight, sensorRotation);

        // 保存旋转后的 NV21（用于截图）
        lastRotatedNv21 = rotated;

        // 转为 JPEG 并 Base64
        int w = rotatedWidth;
        int h = rotatedHeight;

        // 前置摄像头镜像翻转
        byte[] display = rotated;
        if (facing == Camera.CameraInfo.CAMERA_FACING_FRONT) {
            display = mirrorNv21(rotated, w, h);
        }

        YuvImage yuv = new YuvImage(display, ImageFormat.NV21, w, h, null);
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        yuv.compressToJpeg(new Rect(0, 0, w, h), 60, out);
        String b64 = Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP);
        lastFrameB64 = b64;

        // 如果 VideoBridge 正在录制，推送帧
        VideoBridge vb = videoBridge;
        if (vb != null) {
            vb.onVideoFrame(rotated, w, h);
        }
    }

    /**
     * 旋转 NV21 数据，不经过 Bitmap
     */
    private byte[] rotateNv21(byte[] data, int w, int h, int rotation) {
        if (rotation == 0) {
            // 不需要旋转，直接复制
            byte[] out = new byte[data.length];
            System.arraycopy(data, 0, out, 0, data.length);
            return out;
        }

        int outW = (rotation == 90 || rotation == 270) ? h : w;
        int outH = (rotation == 90 || rotation == 270) ? w : h;
        byte[] out = new byte[data.length];

        int ySize = w * h;
        int uvSize = data.length - ySize;

        if (rotation == 90) {
            // 顺时针旋转 90°
            for (int i = 0; i < h; i++) {
                for (int j = 0; j < w; j++) {
                    out[j * outW + (outH - 1 - i)] = data[i * w + j];
                }
            }
            // UV 分量旋转
            for (int i = 0; i < h / 2; i++) {
                for (int j = 0; j < w / 2; j++) {
                    int srcIdx = ySize + i * w + j * 2;
                    int dstIdx = ySize + j * outW + (outH / 2 - 1 - i) * 2;
                    out[dstIdx] = data[srcIdx];
                    out[dstIdx + 1] = data[srcIdx + 1];
                }
            }
        } else if (rotation == 180) {
            // 旋转 180°
            for (int i = 0; i < h; i++) {
                for (int j = 0; j < w; j++) {
                    out[(h - 1 - i) * w + (w - 1 - j)] = data[i * w + j];
                }
            }
            for (int i = 0; i < h / 2; i++) {
                for (int j = 0; j < w / 2; j++) {
                    int srcIdx = ySize + i * w + j * 2;
                    int dstIdx = ySize + (h / 2 - 1 - i) * w + (w / 2 - 1 - j) * 2;
                    out[dstIdx] = data[srcIdx];
                    out[dstIdx + 1] = data[srcIdx + 1];
                }
            }
        } else if (rotation == 270) {
            // 顺时针旋转 270°（即逆时针 90°）
            for (int i = 0; i < h; i++) {
                for (int j = 0; j < w; j++) {
                    out[(outW - 1 - j) * outW + i] = data[i * w + j];
                }
            }
            for (int i = 0; i < h / 2; i++) {
                for (int j = 0; j < w / 2; j++) {
                    int srcIdx = ySize + i * w + j * 2;
                    int dstIdx = ySize + (outW / 2 - 1 - j) * outW + i * 2;
                    out[dstIdx] = data[srcIdx];
                    out[dstIdx + 1] = data[srcIdx + 1];
                }
            }
        }

        return out;
    }

    /**
     * 水平镜像翻转 NV21 图像
     */
    private byte[] mirrorNv21(byte[] data, int w, int h) {
        byte[] out = new byte[data.length];
        int ySize = w * h;

        // Y 分量水平镜像
        for (int i = 0; i < h; i++) {
            for (int j = 0; j < w; j++) {
                out[i * w + (w - 1 - j)] = data[i * w + j];
            }
        }

        // UV 分量水平镜像
        for (int i = 0; i < h / 2; i++) {
            for (int j = 0; j < w / 2; j++) {
                int srcIdx = ySize + i * w + j * 2;
                int dstIdx = ySize + i * w + (w / 2 - 1 - j) * 2;
                out[dstIdx] = data[srcIdx];
                out[dstIdx + 1] = data[srcIdx + 1];
            }
        }

        return out;
    }
}