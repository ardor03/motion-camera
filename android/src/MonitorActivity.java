package io.motioncamera.phone;

import android.Manifest;
import android.app.Activity;
import android.content.*;
import android.content.pm.PackageManager;
import android.graphics.*;
import android.os.*;
import android.text.InputType;
import android.view.*;
import android.widget.*;
import java.net.URI;
import java.util.Locale;

public final class MonitorActivity extends Activity {
    private EditText address, key;
    private TextView state;
    private Button connect, apply, whole;
    private Preview canvas;
    private final Handler ui = new Handler(Looper.getMainLooper());
    private SharedPreferences settings;

    private int dp(int n) { return (int)(getResources().getDisplayMetrics().density*n+.5f); }
    private TextView label(String text, int size) {
        TextView v=new TextView(this); v.setText(text); v.setTextSize(size); return v;
    }
    private Button button(String name) {
        Button b=new Button(this); b.setText(name); b.setAllCaps(false); return b;
    }
    @Override public void onCreate(Bundle stateBundle) {
        super.onCreate(stateBundle);
        settings=getSharedPreferences("connection", MODE_PRIVATE);
        ScrollView scroll=new ScrollView(this);
        LinearLayout body=new LinearLayout(this); body.setOrientation(LinearLayout.VERTICAL);
        body.setPadding(dp(16),dp(14),dp(16),dp(20));
        if (Build.VERSION.SDK_INT>=30) scroll.setOnApplyWindowInsetsListener((v,insets)->{
            android.graphics.Insets bars=insets.getInsets(WindowInsets.Type.systemBars()|WindowInsets.Type.displayCutout());
            v.setPadding(bars.left,bars.top,bars.right,bars.bottom); return insets;
        });
        scroll.addView(body); setContentView(scroll);
        body.setFocusableInTouchMode(true); body.requestFocus();
        body.addView(label("Motion Camera",27));
        body.addView(label("Linux receiver",14));
        address=new EditText(this); address.setSingleLine(); address.setContentDescription("Linux receiver");
        address.setHint("192.168.1.50:8765"); address.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_URI);
        address.setText(settings.getString("address","")); body.addView(address);
        body.addView(label("Pairing key",14)); key=new EditText(this); key.setSingleLine();
        key.setContentDescription("Pairing key"); key.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        key.setText(settings.getString("key","")); body.addView(key);
        connect=button("Connect camera"); body.addView(connect);
        connect.setOnClickListener(v->{if(CameraService.running) stop(); else begin();});
        state=label("Disconnected",16); body.addView(state);
        canvas=new Preview(); body.addView(canvas,new LinearLayout.LayoutParams(-1,dp(205)));
        body.addView(label("Drag across the preview to select an area, then apply it. Clips keep the full frame.",14));
        LinearLayout actions=new LinearLayout(this); body.addView(actions);
        whole=button("Full frame"); apply=button("Apply & monitor");
        actions.addView(whole); actions.addView(apply);
        whole.setOnClickListener(v->{canvas.rect.set(0,0,1,1); canvas.invalidate();});
        apply.setOnClickListener(v->{
            String area=canvas.coordinates(); settings.edit().putString("zone",area).apply();
            CameraService.zone=area; refresh();
        });
    }

    private void begin() {
        if (checkSelfPermission(Manifest.permission.CAMERA)!=PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA},7); return;
        }
        String raw=address.getText().toString().trim();
        String token=key.getText().toString().trim();
        if (token.isEmpty()) {key.setError("Enter the key printed by the Linux receiver"); return;}
        try {
            URI u=new URI(raw.contains("://")?raw:"http://"+raw);
            if (!"http".equals(u.getScheme()) || u.getHost()==null || u.getUserInfo()!=null ||
                u.getQuery()!=null || u.getFragment()!=null || (u.getPath()!=null && !u.getPath().matches("/?")))
                throw new IllegalArgumentException();
            int port=u.getPort()==-1?8765:u.getPort();
            if(port<1 || port>65535) throw new IllegalArgumentException();
            String endpoint=new URI("http",null,u.getHost(),port,null,null,null).toString();
            settings.edit().putString("address",raw).putString("key",token).apply();
            startForegroundService(new Intent(this,CameraService.class).putExtra("address",endpoint).putExtra("key",token));
            ((android.view.inputmethod.InputMethodManager)getSystemService(INPUT_METHOD_SERVICE)).hideSoftInputFromWindow(key.getWindowToken(),0);
        } catch(Exception e){address.setError("Use the Linux LAN address and port, for example 192.168.1.50:8765");}
    }
    private void stop() { startService(new Intent(this,CameraService.class).setAction("stop")); }
    @Override public void onRequestPermissionsResult(int request,String[] perms,int[] results) {
        super.onRequestPermissionsResult(request,perms,results);
        if(request==7 && results.length>0 && results[0]==PackageManager.PERMISSION_GRANTED) begin();
        else Toast.makeText(this,"Camera access is required to stream video.",Toast.LENGTH_LONG).show();
    }
    private void refresh() {
        boolean active=CameraService.running;
        String action=active?"Disconnect camera":"Connect camera";
        if(!action.contentEquals(connect.getText())) connect.setText(action);
        address.setEnabled(!active); key.setEnabled(!active);
        apply.setEnabled(active && CameraService.preview!=null); whole.setEnabled(apply.isEnabled());
        String status=CameraService.status;
        if(active && !CameraService.zone.equals("preview") && !CameraService.zone.equals(CameraService.confirmed))
            status += " · applying zone";
        if(!status.contentEquals(state.getText())) state.setText(status);
        canvas.invalidate();
    }
    private final Runnable tick=new Runnable(){public void run(){refresh();ui.postDelayed(this,400);}};
    @Override public void onResume(){super.onResume(); ui.post(tick);}
    @Override public void onPause(){ui.removeCallbacks(tick);super.onPause();}

    private final class Preview extends View {
        final RectF rect=new RectF(0,0,1,1), bounds=new RectF();
        final Paint paint=new Paint(Paint.ANTI_ALIAS_FLAG|Paint.FILTER_BITMAP_FLAG);
        float x0,y0; boolean drawing;
        Preview(){
            super(MonitorActivity.this);
            setContentDescription("Camera preview and detection zone");
            String[] v=settings.getString("zone","0,0,1,1").split(",");
            if(v.length==4) rect.set(Float.parseFloat(v[0]),Float.parseFloat(v[1]),Float.parseFloat(v[2]),Float.parseFloat(v[3]));
        }
        String coordinates(){return String.format(Locale.US,"%.5f,%.5f,%.5f,%.5f",rect.left,rect.top,rect.right,rect.bottom);}
        @Override protected void onDraw(Canvas c){
            c.drawColor(0xff182128);
            Bitmap frame=CameraService.preview;
            if(frame==null){bounds.setEmpty();return;}
            float scale=Math.min(getWidth()/(float)frame.getWidth(),getHeight()/(float)frame.getHeight());
            float w=frame.getWidth()*scale,h=frame.getHeight()*scale;
            bounds.set((getWidth()-w)/2,(getHeight()-h)/2,(getWidth()+w)/2,(getHeight()+h)/2);
            paint.setStyle(Paint.Style.FILL);paint.setColor(0xffffffff);
            c.drawBitmap(frame,null,bounds,paint);
            paint.setColor(0xff54eab2); paint.setStyle(Paint.Style.STROKE); paint.setStrokeWidth(dp(2));
            c.drawRect(bounds.left+w*rect.left,bounds.top+h*rect.top,bounds.left+w*rect.right,bounds.top+h*rect.bottom,paint);
        }
        @Override public boolean onTouchEvent(android.view.MotionEvent e){
            if(bounds.isEmpty())return false;
            float x=Math.max(0,Math.min(1,(e.getX()-bounds.left)/bounds.width()));
            float y=Math.max(0,Math.min(1,(e.getY()-bounds.top)/bounds.height()));
            switch(e.getActionMasked()){
            case MotionEvent.ACTION_DOWN:
                if(!bounds.contains(e.getX(),e.getY()))return false;
                x0=x;y0=y;drawing=true;getParent().requestDisallowInterceptTouchEvent(true);return true;
            case MotionEvent.ACTION_MOVE: case MotionEvent.ACTION_UP:
                if(!drawing)return false;
                if(Math.abs(x-x0)>.005f && Math.abs(y-y0)>.005f)rect.set(Math.min(x,x0),Math.min(y,y0),Math.max(x,x0),Math.max(y,y0));
                invalidate();
                if(e.getActionMasked()==MotionEvent.ACTION_UP){drawing=false;getParent().requestDisallowInterceptTouchEvent(false);performClick();}
                return true;
            case MotionEvent.ACTION_CANCEL:drawing=false; getParent().requestDisallowInterceptTouchEvent(false);return true;
            default:return false;
            }
        }
        @Override public boolean performClick(){super.performClick();return true;}
    }
}
