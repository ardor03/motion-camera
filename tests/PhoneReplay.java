import io.motioncamera.phone.Wire;
import java.io.File;
import java.util.Arrays;

/** Exercise the phone's real HTTP client with deterministic camera-shaped H.264 segments. */
public class PhoneReplay {
    public static void main(String[] args) throws Exception {
        Wire client = new Wire(args[0], args[1]);
        File[] files = new File(args[2]).listFiles((dir, name) -> name.endsWith(".mp4"));
        Arrays.sort(files);
        for (int i=0; i<files.length; i++) {
            String zone = i<3 ? "preview" : "0.5,0,1,1";
            Wire.Reply reply = client.send(i, i*1000000L, (i+1)*1000000L, zone, files[i]);
            if (reply.preview.length<2 || (reply.preview[0]&255)!=255 || (reply.preview[1]&255)!=216)
                throw new AssertionError("Reply has no JPEG preview");
            if (i==0 && !"Preview".equals(reply.status)) throw new AssertionError(reply.status);
            if (i==25) client.send(i, i*1000000L, (i+1)*1000000L, zone, files[i]);
        }
        client.end();
    }
}
