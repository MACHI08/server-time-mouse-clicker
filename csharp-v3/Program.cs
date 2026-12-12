using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using System.Web.Script.Serialization;

namespace Clicker {
 static class Util {
  public static double Mono() { return (double)Stopwatch.GetTimestamp()/Stopwatch.Frequency; }
  public static double Now() { return (DateTime.UtcNow-new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc)).TotalSeconds; }
  public static double Median(IEnumerable<double> values) { var a=values.OrderBy(x=>x).ToArray(); return a.Length%2==1?a[a.Length/2]:(a[a.Length/2-1]+a[a.Length/2])/2; }
  public static string Fmt(double unix) { return new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc).AddSeconds(unix).ToLocalTime().ToString("yyyy-MM-dd HH:mm:ss.fff"); }
 }
 class SiteSample { public long Second; public double Start,End,Rtt; }
 class Clock {
  readonly object gate=new object(); string url; int generation; double baseUtc,baseMono,baseWall,ntpAge,siteAge,phase,width,latency; bool ntpValid,siteValid; string status="NTP 동기화 대기 중", siteStatus="사이트 추정 대기 중";
  public Clock(string u) {url=u;} public void SetUrl(string value) {lock(gate){url=value;generation++;siteValid=false;siteStatus="사이트 추정 대기 중";}}
  public static bool Estimate(List<SiteSample> s,double off,out double value,out double w) {value=0;w=0;if(s.Count<5||s.Select(x=>x.Second).Distinct().Count()<2)return false;double lo=s.Max(x=>x.Second-x.End-off),hi=s.Min(x=>x.Second+1-x.Start-off);w=(hi-lo)*1000;if(w<=0||w>500)return false;value=(lo+hi)/2;return true;}
  static double ReadNtp(string host) {
   using(var sock=new UdpClient()) { sock.Client.ReceiveTimeout=1200;sock.Connect(host,123);byte[] p=new byte[48];p[0]=0x23;double now=Util.Now()+2208988800.0;uint sec=(uint)now; uint frac=(uint)((now-sec)*4294967296.0);Write32(p,40,sec);Write32(p,44,frac);double t1=Util.Now(),m1=Util.Mono();sock.Send(p,p.Length); IPEndPoint remote=null;byte[] r=sock.Receive(ref remote);double t4=Util.Now(),m4=Util.Mono(); if(r.Length<48||(r[0]>>6)==3||(r[0]&7)!=4||r[1]<1||r[1]>15||!p.Skip(40).Take(8).SequenceEqual(r.Skip(24).Take(8))||Math.Abs((t4-t1)-(m4-m1))>.05)throw new Exception("NTP 응답 오류"); double t2=Read32(r,32)-2208988800.0+Read32(r,36)/4294967296.0,t3=Read32(r,40)-2208988800.0+Read32(r,44)/4294967296.0;double delay=(t4-t1)-(t3-t2);if(delay<-.02||delay>.3)throw new Exception("NTP 지연");return ((t2-t1)+(t3-t4))/2; }
  }
  static void Write32(byte[] b,int i,uint v){b[i]=(byte)(v>>24);b[i+1]=(byte)(v>>16);b[i+2]=(byte)(v>>8);b[i+3]=(byte)v;} static uint Read32(byte[] b,int i){return (uint)b[i]<<24|(uint)b[i+1]<<16|(uint)b[i+2]<<8|b[i+3];}
  static SiteSample Fetch(string url) { double start=Util.Now(),ms=Util.Mono();var req=(HttpWebRequest)WebRequest.Create(url);req.Method="HEAD";req.Timeout=1500;req.ReadWriteTimeout=1500;req.UserAgent="Mozilla/5.0 ClickTiming/3.0";req.Headers[HttpRequestHeader.CacheControl]="no-cache"; HttpWebResponse resp=null;try{try{resp=(HttpWebResponse)req.GetResponse();}catch(WebException ex){resp=ex.Response as HttpWebResponse;if(resp==null)throw;}using(resp){string date=resp.Headers[HttpResponseHeader.Date],age=resp.Headers[HttpResponseHeader.Age];int a;if(int.TryParse(age,out a)&&a>0)throw new Exception("캐시 응답");DateTimeOffset dt;if(!DateTimeOffset.TryParse(date,CultureInfo.InvariantCulture,DateTimeStyles.AssumeUniversal,out dt))throw new Exception("Date 없음");double end=Util.Now(),me=Util.Mono();if(Math.Abs((end-start)-(me-ms))>.05)throw new Exception("PC 시계 변경");return new SiteSample{Second=(long)(dt.UtcDateTime-new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc)).TotalSeconds,Start=start,End=end,Rtt=me-ms};}}catch{if(resp!=null)resp.Close();throw;} }
  public void SyncNtp(){
   var offsets=new List<double>();
   foreach(var host in new[]{"time.google.com","time.cloudflare.com","time.windows.com","pool.ntp.org"})try{offsets.Add(ReadNtp(host));}catch{}
   AcceptNtpSamples(offsets);
  }
  internal void AcceptNtpSamples(List<double> offsets){
   lock(gate){
    if(offsets.Count<2||offsets.Max()-offsets.Min()>.2){status=ntpValid?"NTP 재측정 실패: 마지막 정상 측정값 사용 중":"NTP 동기화 실패 또는 불안정";return;}
    double off=Util.Median(offsets),wall=Util.Now(),mono=Util.Mono();
    baseUtc=wall+off;baseWall=wall;baseMono=mono;ntpAge=mono;ntpValid=true;
    status=String.Format("NTP: {0}개 서버 | 서버 간 범위 {1:F1}ms",offsets.Count,(offsets.Max()-offsets.Min())*1000);
   }
  }
  public void SyncSite(){
   string target; int gen; lock(gate){target=url;gen=generation;}
   double current,rtt;string info;if(!Snapshot(false,out current,out info,out rtt))return;
   double offset=current-Util.Now(), started=Util.Mono();var samples=new List<SiteSample>();
   for(int i=0;i<12&&Util.Mono()-started<8;i++){
    lock(gate){if(gen!=generation)return;}
    try{samples.Add(Fetch(target));}catch{}
    if(i<11)Thread.Sleep(150);
   }
   double endNow,endRtt;string endInfo;bool clockValid=Snapshot(false,out endNow,out endInfo,out endRtt);
   double newOffset=clockValid?endNow-Util.Now():0;
   double val=0,w=0;bool valid=clockValid&&Math.Abs(newOffset-offset)<.03&&Estimate(samples,offset,out val,out w);
   if(!valid){val=0;w=0;}
   lock(gate){if(gen!=generation)return;latency=samples.Count>0?samples.Min(x=>x.Rtt)*1000:0;
    if(valid){phase=val;width=w;siteAge=Util.Mono();siteValid=true;siteStatus=String.Format("사이트 추정 {0:+0;-0;0}ms | 조건부 범위 폭 {1:F0}ms",val*1000,width);}
    else siteStatus=siteValid?"사이트 재측정 실패: 마지막 정상 측정값 사용 중":"사이트 추정 불가: 측정 부족 또는 불안정";
   }
  }
  public bool Snapshot(bool site,out double val,out string info,out double rtt){lock(gate){double m=Util.Mono(),elapsed=m-baseMono;rtt=latency;val=0;if(!ntpValid||m-ntpAge>60||Math.Abs(Util.Now()-(baseWall+elapsed))>.1){info="NTP 동기화 실패 또는 만료";return false;}val=baseUtc+elapsed;if(site){if(!siteValid||m-siteAge>60){info=siteStatus+" (예약 불가)";return false;}val+=phase;info=siteStatus;info+=String.Format(" | 마지막 정상 측정 {0:F0}초 전",m-siteAge);return true;}info=status+String.Format(" | 마지막 정상 측정 {0:F0}초 전",m-ntpAge);return true;}}
 }
 static class Mouse {
  [StructLayout(LayoutKind.Sequential)] public struct POINT {public int x,y;}
  [StructLayout(LayoutKind.Sequential)] public struct MOUSEINPUT {public int dx,dy;public uint data,flags,time;public UIntPtr extra;}
  [StructLayout(LayoutKind.Explicit)] public struct UNION { [FieldOffset(0)]public MOUSEINPUT mi; [FieldOffset(0)]public KEYBDINPUT ki; [FieldOffset(0)]public HARDWAREINPUT hi; }
  [StructLayout(LayoutKind.Sequential)] public struct KEYBDINPUT {public ushort vk,scan;public uint flags,time;public UIntPtr extra;}
  [StructLayout(LayoutKind.Sequential)] public struct HARDWAREINPUT {public uint msg;public ushort low,high;}
  [StructLayout(LayoutKind.Sequential)] public struct INPUT {public uint type;public UNION u;}
  [DllImport("user32.dll",SetLastError=true)] static extern uint SendInput(uint n,INPUT[] inputs,int size);
  [DllImport("user32.dll")]static extern bool GetCursorPos(out POINT p);
  [DllImport("winmm.dll")] public static extern uint timeBeginPeriod(uint ms);
  [DllImport("winmm.dll")] public static extern uint timeEndPeriod(uint ms);
  public static ClickResult Click(){POINT p;if(!GetCursorPos(out p))throw new Exception("커서 위치를 읽지 못했습니다.");var inputs=new INPUT[2];inputs[0].u.mi.flags=2;inputs[1].u.mi.flags=4;double at=Util.Mono();uint sent=SendInput(2,inputs,Marshal.SizeOf(typeof(INPUT)));if(sent!=2){if(sent==1)SendInput(1,new[]{inputs[1]},Marshal.SizeOf(typeof(INPUT)));throw new Exception("입력 전송 실패 ("+sent+"/2)");}return new ClickResult { Position="("+p.x+", "+p.y+")", SendMono=at };}
 }
 class ClickResult { public string Position; public double SendMono; }
 class Scheduler {
  readonly object gate=new object();readonly Clock clock;readonly Func<ClickResult> click;public volatile bool Running=true;double target;int generation;bool active,site;int delay;string status="예약 비활성";public string Status{get{lock(gate)return status;}}
  public Scheduler(Clock c):this(c,Mouse.Click){} public Scheduler(Clock c,Func<ClickResult> action){clock=c;click=action;} public bool Arm(double t,int d,bool useSite){double now,rtt;string info;if(!clock.Snapshot(useSite,out now,out info,out rtt)){lock(gate)status="예약 실패: "+info;return false;}if(t<=now){lock(gate)status="예약 실패: 목표 시각은 미래여야 합니다.";return false;}lock(gate){target=t;delay=d;site=useSite;generation++;active=true;status="예약 중: "+Util.Fmt(t)+" +"+d+"ms | 현재 커서 위치 클릭";}return true;}
  public void Cancel(){lock(gate){generation++;active=false;status="예약 취소됨";}}
  public void Stop(){lock(gate){Running=false;generation++;active=false;}}
  void Log(string text){try{File.AppendAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"click-history.log"),DateTime.Now.ToString("o")+" | "+text+Environment.NewLine,Encoding.UTF8);}catch{}}
  public void Loop(){
   int freezeGeneration=-1;double frozenMono=0,frozenNow=0;
   while(Running){
    double t;int g,d;bool mode;lock(gate){if(!active){t=0;g=0;d=0;mode=false;}else{t=target;g=generation;d=delay;mode=site;}}
    if(t==0){freezeGeneration=-1;Thread.Sleep(20);continue;}
    double now,rtt;string info;
    if(!clock.Snapshot(mode,out now,out info,out rtt)){lock(gate){if(g==generation){active=false;status="예약 취소: "+info;Log(status);}}continue;}
    double snapMono=Util.Mono();double rem=t+d/1000.0-now;
    if(freezeGeneration!=g&&rem<=1&&rem>0){freezeGeneration=g;frozenMono=snapMono;frozenNow=now;}
    if(freezeGeneration==g){double projected=frozenNow+(snapMono-frozenMono);if(Math.Abs(now-projected)>.1){lock(gate){if(g==generation){active=false;status="예약 취소: 목표 직전 기준 시각이 100ms 이상 변경됨";Log(status);}}continue;}now=projected;rem=t+d/1000.0-now;}
    if(rem>0){if(rem>.004)Thread.Sleep(rem>.1?50:1);else Thread.SpinWait(128);continue;}
    lock(gate){if(g!=generation||!active)continue;active=false;
     if(now-t>2){status="예약 취소: 목표 시각이 너무 지났습니다.";Log(status);continue;}
     try{ClickResult result=click();double delta=(now+(result.SendMono-snapMono)-t)*1000;
      status=String.Format("입력 전송 완료 {0} | 전송 직전 목표 대비 약 {1:+0.0;-0.0;0.0}ms",result.Position,delta);Log(status+" | 기준="+(mode?"사이트 추정":"NTP")+" | 목표="+Util.Fmt(t));
     }catch(Exception e){status="입력 전송 실패: "+e.Message;Log(status);}
    }
   }
  }

 }
 class MainForm:Form {
  readonly string settingsPath=Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"settings.json"); readonly JavaScriptSerializer json=new JavaScriptSerializer(); Clock clock; Scheduler scheduler; readonly AutoResetEvent siteSyncEvent=new AutoResetEvent(false); volatile bool running=true; System.Windows.Forms.Timer timer; TextBox url,preset,delay; Label big,siteInfo,ntpInfo,rttInfo,scheduleInfo,cursorInfo,warning,notice; RadioButton ntpRadio,siteRadio; Button apply; NumericUpDown[] parts=new NumericUpDown[7]; string applied="";bool loading;
  static readonly string[] names={"year","month","day","hour","minute","second","millisecond"};
  public MainForm(){ Text="서버 시간 클릭 도우미 C# v3.1"; ClientSize=new Size(780,590);MinimumSize=new Size(780,590); Font=new Font("Malgun Gothic",9);StartPosition=FormStartPosition.CenterScreen;
   var saved=LoadSettings(); string address=Get(saved,"target_url","https://store.frommyarti.com/"); if(!ValidUrl(address))address="https://store.frommyarti.com/";clock=new Clock(address);scheduler=new Scheduler(clock);
   var panel=new FlowLayoutPanel{Dock=DockStyle.Fill,FlowDirection=FlowDirection.TopDown,WrapContents=false,AutoScroll=true,Padding=new Padding(16)};Controls.Add(panel);
   panel.Controls.Add(LabelRow("대상 서버"));var urlRow=Row();url=new TextBox{Width=600,Text=address};urlRow.Controls.Add(url);urlRow.Controls.Add(Button("주소 적용",delegate{if(!ValidUrl(url.Text)){notice.Text="주소 오류: http 또는 https 주소를 입력하세요.";return;}scheduler.Cancel();clock.SetUrl(url.Text.Trim());Save();siteSyncEvent.Set();}));panel.Controls.Add(urlRow);
   big=new Label{Text="--:--:--.---",AutoSize=true,Font=new Font("Consolas",27,FontStyle.Bold),Margin=new Padding(190,14,0,3)};panel.Controls.Add(big);siteInfo=LabelRow("사이트 추정 대기 중");panel.Controls.Add(siteInfo);
   var basis=Row();basis.Controls.Add(new Label{Text="예약 기준:",AutoSize=true,Margin=new Padding(0,8,8,0)});ntpRadio=new RadioButton{Text="NTP 기준",Checked=true,AutoSize=true};siteRadio=new RadioButton{Text="사이트 추정",AutoSize=true};ntpRadio.CheckedChanged+=delegate{scheduler.Cancel();};basis.Controls.Add(ntpRadio);basis.Controls.Add(siteRadio);panel.Controls.Add(basis);
   panel.Controls.Add(LabelRow("목표 클릭 시각 (PC 현지 시간)"));var shortcuts=Row();shortcuts.Controls.Add(Button("오늘 날짜",delegate{SetDate(DateTime.Now);}));shortcuts.Controls.Add(Button("내일 날짜",delegate{SetDate(DateTime.Now.AddDays(1));}));shortcuts.Controls.Add(Button("현재 시각",delegate{DateTime n=DateTime.Now;parts[3].Value=n.Hour;parts[4].Value=n.Minute;parts[5].Value=n.Second;parts[6].Value=0;}));panel.Controls.Add(shortcuts);
   var targetRow=Row();int[] mins={1,1,1,0,0,0,0},maxs={9999,12,31,23,59,59,999},defaults={DateTime.Now.Year,DateTime.Now.Month,DateTime.Now.Day,0,0,0,0};string[] suffix={"년","월","일","시","분","초","ms"}; for(int i=0;i<7;i++){int v;if(!int.TryParse(Get(saved,names[i],defaults[i].ToString()),out v))v=defaults[i];v=Math.Max(mins[i],Math.Min(maxs[i],v));var num=new NumericUpDown{Minimum=mins[i],Maximum=maxs[i],Value=v,Width=i==0?62:i==6?54:45,TextAlign=HorizontalAlignment.Center};parts[i]=num;num.ValueChanged+=delegate{Changed();};targetRow.Controls.Add(num);targetRow.Controls.Add(new Label{Text=suffix[i],AutoSize=true,Margin=new Padding(0,8,3,0)});}apply=Button("예약 적용",delegate{Arm();});targetRow.Controls.Add(apply);panel.Controls.Add(targetRow);
   panel.Controls.Add(LabelRow("밀리초 000 = 정각, 850 = 해당 초에서 0.850초 뒤"));var presetRow=Row();presetRow.Controls.Add(new Label{Text="시간 프리셋",AutoSize=true,Margin=new Padding(0,8,6,0)});preset=new TextBox{Width=420};presetRow.Controls.Add(preset);presetRow.Controls.Add(Button("붙여넣기",delegate{try{preset.Text=Clipboard.GetText();ApplyPreset();}catch(Exception e){notice.Text="클립보드 오류: "+e.Message;}}));presetRow.Controls.Add(Button("입력값 적용",delegate{ApplyPreset();}));panel.Controls.Add(presetRow);
   var control=Row();control.Controls.Add(new Label{Text="목표 후 지연(ms)",AutoSize=true,Margin=new Padding(0,8,5,0)});delay=new TextBox{Text="0",Width=50};delay.TextChanged+=delegate{Changed();};control.Controls.Add(delay);control.Controls.Add(Button("예약 취소",delegate{scheduler.Cancel();}));control.Controls.Add(Button("타이밍 시험",delegate{TimingTest();}));control.Controls.Add(new Label{Text="목표 시각 전에 마우스를 클릭 위치에 두세요",AutoSize=true,Margin=new Padding(8,8,0,0)});panel.Controls.Add(control);
   warning=new Label{AutoSize=true,ForeColor=Color.Firebrick};panel.Controls.Add(warning);notice=new Label{AutoSize=true,ForeColor=Color.DarkBlue};panel.Controls.Add(notice);ntpInfo=LabelRow("");panel.Controls.Add(ntpInfo);rttInfo=LabelRow("");panel.Controls.Add(rttInfo);scheduleInfo=LabelRow("");panel.Controls.Add(scheduleInfo);cursorInfo=LabelRow("");panel.Controls.Add(cursorInfo);applied=Current();loading=false;
   FormClosing+=delegate{running=false;scheduler.Stop();siteSyncEvent.Set();Mouse.timeEndPeriod(1);};Mouse.timeBeginPeriod(1);
   var ntpThread=new Thread(delegate(){while(running){clock.SyncNtp();for(int i=0;i<50&&running;i++)Thread.Sleep(100);}}){IsBackground=true};ntpThread.Start();
   var siteThread=new Thread(delegate(){while(running){clock.SyncSite();if(!running)break;siteSyncEvent.WaitOne(10000);}}){IsBackground=true};siteThread.Start();var clickThread=new Thread(scheduler.Loop){IsBackground=true,Priority=ThreadPriority.AboveNormal};clickThread.Start();timer=new System.Windows.Forms.Timer{Interval=33};timer.Tick+=delegate{Render();};timer.Start();Render();
  }
  static FlowLayoutPanel Row(){return new FlowLayoutPanel{Width=735,Height=34,WrapContents=false,Margin=new Padding(0,2,0,2)};} static Label LabelRow(string s){return new Label{Text=s,AutoSize=true,Margin=new Padding(0,4,0,4)};} static Button Button(string s,EventHandler action){var b=new Button{Text=s,AutoSize=true,Height=29};b.Click+=action;return b;}
  Dictionary<string,object> LoadSettings(){try{return json.Deserialize<Dictionary<string,object>>(File.ReadAllText(settingsPath,Encoding.UTF8));}catch{return new Dictionary<string,object>();}} static string Get(Dictionary<string,object> d,string key,string fallback){object o;return d.TryGetValue(key,out o)?Convert.ToString(o):fallback;} static bool ValidUrl(string s){Uri u;return Uri.TryCreate(s.Trim(),UriKind.Absolute,out u)&&(u.Scheme=="http"||u.Scheme=="https");}
  void Save(){try{var o=new Dictionary<string,object>();o["target_url"]=url.Text.Trim();for(int i=0;i<7;i++)o[names[i]]=((int)parts[i].Value).ToString();File.WriteAllText(settingsPath,json.Serialize(o),new UTF8Encoding(false));}catch(Exception e){notice.Text="설정 저장 실패: "+e.Message;}}
  string Current(){return String.Join("|",parts.Select(x=>x.Value.ToString()).ToArray())+"|"+delay.Text.Trim();} void Changed(){if(loading||apply==null||delay==null||warning==null)return;bool dirty=Current()!=applied;apply.Text=dirty?"● 예약 적용 필요":"예약 적용";apply.BackColor=dirty?Color.FromArgb(210,55,35):SystemColors.Control;apply.ForeColor=dirty?Color.White:SystemColors.ControlText;warning.Text=dirty?"변경 사항 미적용: 기존 예약이 있다면 기존 시각에 실행됩니다.":"";}
  void TimingTest(){notice.Text="대기 시험 중 (실제 클릭 없음)";var worker=new Thread(delegate(){var a=new List<double>();for(int i=0;i<5;i++){double target=Util.Mono()+.3;while(running){double rem=target-Util.Mono();if(rem<=0)break;if(rem>.004)Thread.Sleep(1);else Thread.SpinWait(128);}a.Add((Util.Mono()-target)*1000);}if(running)try{BeginInvoke((MethodInvoker)delegate{notice.Text=String.Format("대기 시험 (실제 클릭 없음): 중앙값 {0:F2}ms / 최대 {1:F2}ms",Util.Median(a),a.Max());});}catch{}}){IsBackground=true};worker.Start();}
  void SetDate(DateTime d){parts[0].Value=d.Year;parts[1].Value=d.Month;parts[2].Value=d.Day;}
  void ApplyPreset(){string s=preset.Text.Trim();long ms;if(!s.StartsWith("CLICKTIME1:")||!long.TryParse(s.Substring(11),out ms)){notice.Text="프리셋 형식 오류";return;}try{DateTime dt=new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc).AddMilliseconds(ms).ToLocalTime();scheduler.Cancel();loading=true;int[] a={dt.Year,dt.Month,dt.Day,dt.Hour,dt.Minute,dt.Second,dt.Millisecond};for(int i=0;i<7;i++)parts[i].Value=a[i];loading=false;Changed();notice.Text="목표 시각 입력됨: 예약 적용 버튼을 누르세요.";}catch{loading=false;notice.Text="프리셋 시각이 유효하지 않습니다.";}}
  void Arm(){notice.Text="";int d;if(!int.TryParse(delay.Text,out d)||d<0||d>1000){notice.Text="지연은 0~1000ms로 입력하세요.";return;}try{var local=new DateTime((int)parts[0].Value,(int)parts[1].Value,(int)parts[2].Value,(int)parts[3].Value,(int)parts[4].Value,(int)parts[5].Value,(int)parts[6].Value,DateTimeKind.Local);double t=(local.ToUniversalTime()-new DateTime(1970,1,1,0,0,0,DateTimeKind.Utc)).TotalSeconds;scheduler.Cancel();if(scheduler.Arm(t,d,siteRadio.Checked)){applied=Current();Changed();Save();}scheduleInfo.Text=scheduler.Status;}catch(ArgumentOutOfRangeException){notice.Text="날짜 또는 시각이 올바르지 않습니다.";}}
  void Render(){double value,rtt;string info;if(clock.Snapshot(false,out value,out info,out rtt)){big.Text=Util.Fmt(value);ntpInfo.Text=info;}else{big.Text="--:--:--.---";ntpInfo.Text=info;}double site,r;string si;if(clock.Snapshot(true,out site,out si,out r))siteInfo.Text="사이트 "+Util.Fmt(site)+" | "+si;else siteInfo.Text=si;rttInfo.Text=rtt>0?String.Format("HTTP 최소 왕복 지연: {0:F1}ms",rtt):"HTTP 왕복 지연: --";scheduleInfo.Text=scheduler.Status;
   scheduleInfo.ForeColor=scheduleInfo.Text.StartsWith("예약 중")?Color.DarkGreen:(scheduleInfo.Text.Contains("실패")||scheduleInfo.Text.Contains("취소"))?Color.Firebrick:Color.Black;
   ntpInfo.ForeColor=ntpInfo.Text.Contains("실패")||ntpInfo.Text.Contains("만료")?Color.Firebrick:Color.Black;
   var p=Cursor.Position;cursorInfo.Text=String.Format("현재 마우스 좌표: X={0}, Y={1}",p.X,p.Y);}
 }
 static class Program {
  [STAThread]static void Main(string[] args){if(args.Contains("--self-test")){SelfTest();return;}ServicePointManager.SecurityProtocol=(SecurityProtocolType)3072;Application.EnableVisualStyles();Application.SetCompatibleTextRenderingDefault(false);Application.Run(new MainForm());}
  static void SelfTest(){var s=new List<SiteSample>{new SiteSample{Second=100,Start=100.8,End=100.82},new SiteSample{Second=100,Start=100.9,End=100.92},new SiteSample{Second=100,Start=100.97,End=100.99},new SiteSample{Second=101,Start=101.02,End=101.04},new SiteSample{Second=101,Start=101.1,End=101.12}};double p,w;if(!Clock.Estimate(s,0,out p,out w)||w>=100)throw new Exception("site estimate test failed");s.Add(new SiteSample{Second=105,Start=101.2,End=101.3});if(Clock.Estimate(s,0,out p,out w))throw new Exception("conflict test failed");var transient=new Clock("https://example.com");transient.AcceptNtpSamples(new List<double>{0,0.001});transient.AcceptNtpSamples(new List<double>());double tv,tr;string ti;if(!transient.Snapshot(false,out tv,out ti,out tr)||!ti.Contains("재측정 실패"))throw new Exception("transient NTP failure must retain prior sample");typeof(Clock).GetField("ntpAge",System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.NonPublic).SetValue(transient,Util.Mono()-61);if(transient.Snapshot(false,out tv,out ti,out tr))throw new Exception("stale sample must not remain valid");if(Marshal.SizeOf(typeof(Mouse.INPUT))!=(IntPtr.Size==8?40:28))throw new Exception("INPUT structure size incorrect");var clock=new Clock("https://example.com");var ty=typeof(Clock);double wall=Util.Now(),mono=Util.Mono();foreach(var pair in new[]{new KeyValuePair<string,object>("baseUtc",wall),new KeyValuePair<string,object>("baseWall",wall),new KeyValuePair<string,object>("baseMono",mono),new KeyValuePair<string,object>("ntpAge",mono),new KeyValuePair<string,object>("ntpValid",true)})ty.GetField(pair.Key,System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.NonPublic).SetValue(clock,pair.Value);int count=0;var sched=new Scheduler(clock,delegate{Interlocked.Increment(ref count);return new ClickResult{Position="test",SendMono=Util.Mono()};});var thread=new Thread(sched.Loop);thread.IsBackground=true;thread.Start();if(!sched.Arm(Util.Now()+.15,0,false))throw new Exception("arm failed");Thread.Sleep(350);if(count!=1)throw new Exception("one click test failed");if(!sched.Arm(Util.Now()+.3,0,false))throw new Exception("second arm failed");sched.Cancel();Thread.Sleep(400);sched.Running=false;thread.Join(1000);if(count!=1)throw new Exception("cancel test failed");var freezeClock=new Clock("https://example.com");freezeClock.AcceptNtpSamples(new List<double>{0,0.001});int freezeClicks=0;var freezeScheduler=new Scheduler(freezeClock,delegate{Interlocked.Increment(ref freezeClicks);return new ClickResult{Position="test",SendMono=Util.Mono()};});var freezeThread=new Thread(freezeScheduler.Loop){IsBackground=true};freezeThread.Start();if(!freezeScheduler.Arm(Util.Now()+.8,0,false))throw new Exception("freeze arm failed");Thread.Sleep(200);var f=typeof(Clock).GetField("baseUtc",System.Reflection.BindingFlags.Instance|System.Reflection.BindingFlags.NonPublic);f.SetValue(freezeClock,(double)f.GetValue(freezeClock)+.25);Thread.Sleep(300);freezeScheduler.Stop();freezeThread.Join(1000);if(freezeClicks!=0||!freezeScheduler.Status.Contains("100ms"))throw new Exception("large clock shift not cancelled");Console.WriteLine("PASS: site interval, NTP failure retention and expiry, INPUT layout, once, cancel, clock shift");}
 }
}

