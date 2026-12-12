package io.motioncamera.phone;

import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.util.UUID;

/** The Android uploader and the cross-platform integration test use the same protocol client. */
public final class Wire {
    private static final byte[] EMPTY = new byte[0];
    private final String address, token;
    private final String session = UUID.randomUUID().toString().replace("-", "");
    private final byte[] uploadBuffer = new byte[16384];

    public Wire(String address, String token) {
        this.address = address;
        this.token = token;
    }

    public static final class Reply {
        public final String status;
        public final byte[] preview;
        Reply(String status, byte[] preview) { this.status = status; this.preview = preview; }
    }

    public static final class HttpError extends IOException {
        public final int code;
        HttpError(int code, String msg) { super("Receiver " + code + ": " + msg); this.code = code; }
    }

    private HttpURLConnection connection(String suffix) throws IOException {
        return post(address + "/camera/" + session + "/" + suffix, token);
    }

    private static HttpURLConnection post(String url, String bearer) throws IOException {
        HttpURLConnection c = (HttpURLConnection)new URL(url).openConnection();
        c.setInstanceFollowRedirects(false);
        c.setConnectTimeout(3500);
        c.setReadTimeout(10000);
        c.setRequestMethod("POST");
        c.setRequestProperty("Authorization", "Bearer " + bearer);
        c.setDoOutput(true);
        return c;
    }

    public static boolean isPairingCode(String value) {
        return value.matches("[0-9]{6}");
    }

    public static String pair(String address, String code) throws IOException {
        if (!isPairingCode(code)) throw new IllegalArgumentException("A pairing code has six digits");
        HttpURLConnection c = post(address + "/pair", code);
        try {
            c.setFixedLengthStreamingMode(0);
            c.getOutputStream().close();
            int status = c.getResponseCode();
            if (status != 200) throw new HttpError(status, "Could not pair");
            String token = new String(read(c.getInputStream(), 1024), StandardCharsets.UTF_8).trim();
            if (token.isEmpty() || isPairingCode(token) || !token.matches("[!-~]+"))
                throw new IOException("Invalid pairing response");
            return token;
        } finally { c.disconnect(); }
    }

    private static byte[] read(InputStream input, int limit) throws IOException {
        if (input == null) return EMPTY;
        try (InputStream in = input; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buf = new byte[8192];
            int n;
            while ((n = in.read(buf)) != -1) {
                if (out.size()+n > limit) throw new IOException("Receiver response too large");
                out.write(buf, 0, n);
            }
            return out.toByteArray();
        }
    }

    public Reply send(long seq, long startUs, long endUs, String zone, File video) throws IOException {
        return send(seq, startUs, endUs, zone, video, true);
    }

    public synchronized Reply send(long seq, long startUs, long endUs, String zone, File video,
            boolean wantPreview) throws IOException {
        HttpURLConnection c = connection(Long.toString(seq));
        try {
            c.setFixedLengthStreamingMode(video.length());
            c.setRequestProperty("Content-Type", "video/mp4");
            c.setRequestProperty("X-Start-Us", Long.toString(startUs));
            c.setRequestProperty("X-End-Us", Long.toString(endUs));
            c.setRequestProperty("X-Zone", zone);
            if (!wantPreview) c.setRequestProperty("X-Preview", "none");
            try (InputStream in = new FileInputStream(video); OutputStream out = c.getOutputStream()) {
                int n;
                while ((n = in.read(uploadBuffer)) != -1) out.write(uploadBuffer, 0, n);
            }
            int code = c.getResponseCode();
            if (code != 200) throw new HttpError(code, new String(read(c.getErrorStream(), 512), "UTF-8"));
            byte[] preview = c.getContentLength() == 0 ? EMPTY : read(c.getInputStream(), 512000);
            return new Reply(c.getHeaderField("X-Camera-Status"), preview);
        } finally { c.disconnect(); }
    }

    public void end() throws IOException {
        HttpURLConnection c = connection("end");
        try {
            c.setFixedLengthStreamingMode(0);
            c.getOutputStream().close();
            if (c.getResponseCode() != 200) throw new IOException("Could not close camera session");
        } finally { c.disconnect(); }
    }
}
