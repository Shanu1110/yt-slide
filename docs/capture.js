"use strict";
const el=id=>document.getElementById(id);
const video=el("view"), url=el("link"), part=el("part");
const message=text=>el("status").textContent=text;
const images=[], canvas=document.createElement("canvas"), small=document.createElement("canvas");
small.width=320;small.height=180;
const ctx=canvas.getContext("2d"), thumb=small.getContext("2d",{willReadFrequently:true});
let session=null, last=null, saved=null, previousTime=0;
function videoId(value){
  try{
    const u=new URL(value);
    const id=u.hostname==="youtu.be"?u.pathname.slice(1):
      /^(www\.|m\.)?youtube\.com$/.test(u.hostname)?u.searchParams.get("v")||u.pathname.split("/")[2]:"";
    return /^[\w-]{11}$/.test(id)?id:"";
  }catch{return ""}
}
function update(){
  const id=videoId(url.value);
  if(id)el("watch").href="https://www.youtube.com/watch?v="+id;
  else el("watch").removeAttribute("href");
  el("start").disabled=!id||!!session||!navigator.mediaDevices?.getDisplayMedia;
  if(!session)message(!navigator.mediaDevices?.getDisplayMedia?"Open this page in desktop Chrome or Edge for tab sharing.":id?"Ready to share the YouTube tab.":"Enter a YouTube video link.");
}
url.oninput=update;
const initial=new URLSearchParams(location.search).get("video");
if(initial&&/^[\w-]{11}$/.test(initial))url.value="https://youtu.be/"+initial;
update();
function difference(a,b){
  let n=0;
  for(let i=0;i<a.length;i+=4)if(Math.abs(a[i]-b[i])+Math.abs(a[i+1]-b[i+1])+Math.abs(a[i+2]-b[i+2])>100)n++;
  return n/(a.length/4);
}
function save(frame){
  if(!frame||saved&&difference(saved,frame.pixels)<.002)return;
  saved=frame.pixels;
  images.push(frame.jpg);
  el("count").textContent=images.length+" captures";
  const p=Math.floor((images.length-1)/100);
  if(!part.options[p])part.add(new Option("",String(p)));
  part.options[p].text="Part "+(p+1)+" · "+(p*100+1)+"–"+images.length;
  part.disabled=el("ppt").disabled=el("pdf").disabled=false;
}
function sample(time){
  const w=video.videoWidth,h=video.videoHeight;
  if(!w||video.readyState<2)return;
  if(w<640||h<360)throw Error("The video or shared tab is below 640 × 360. Enlarge the player and try again.");
  const scale=Math.min(1280/w,720/h,1);
  const width=Math.round(w*scale),height=Math.round(h*scale);
  if(canvas.width!==width||canvas.height!==height){canvas.width=width;canvas.height=height}
  ctx.drawImage(video,0,0,width,height);
  thumb.drawImage(canvas,0,0,320,180);
  const pixels=thumb.getImageData(0,0,320,180).data;
  let lit=0;
  for(let i=0;i<pixels.length;i+=4)if(pixels[i]+pixels[i+1]+pixels[i+2]>80)lit++;
  if(lit<100)return;
  const change=last?difference(last.pixels,pixels):0;
  if(last&&change>.005&&(last.stable||change>.06||time-previousTime>=10)){
    save(last);previousTime=time;
  }
  last={pixels,jpg:canvas.toDataURL("image/jpeg",.94),stable:change<=.005};
  message("Capturing "+width+" × "+height+" · "+Math.floor(time/60)+"m "+Math.floor(time%60)+"s");
}
function finish(reason){
  if(!session)return;
  const s=session;session=null;
  clearInterval(s.timer);
  s.stream?.getTracks().forEach(t=>t.stop());
  video.pause();video.srcObject=null;video.removeAttribute("src");video.load();video.hidden=true;
  if(s.file)URL.revokeObjectURL(s.file);
  save(last);last=saved=null;
  el("file").disabled=el("stop").disabled=false;el("stop").disabled=true;
  el("file").value="";
  update();message(reason||"Finished. Choose a part to download.");
}
el("stop").onclick=()=>finish();
function begin(){
  if(images.length&&!confirm("Replace these captures? Save any parts you need first."))return;
  images.length=part.length=0;
  previousTime=0;last=saved=null;
  el("count").textContent="0 captures";
  el("start").disabled=el("file").disabled=part.disabled=el("ppt").disabled=el("pdf").disabled=true;
  el("stop").disabled=false;video.hidden=false;
  return session={};
}
el("start").onclick=async()=>{
  const s=begin();if(!s)return;
  try{
    const stream=await navigator.mediaDevices.getDisplayMedia({video:{displaySurface:"browser",width:{ideal:1920},height:{ideal:1080}},audio:false,selfBrowserSurface:"exclude",surfaceSwitching:"exclude"});
    if(s!==session){stream.getTracks().forEach(t=>t.stop());return}
    s.stream=stream;
    const track=stream.getVideoTracks()[0];
    if(track.getSettings().displaySurface!=="browser")throw Error("Choose a browser tab only, not a screen or window.");
    track.onended=()=>{if(s===session)finish()};
    video.srcObject=stream;await video.play();
    if(s!==session)return;
    const tick=()=>{try{sample(video.currentTime)}catch(e){finish(e.message)}};
    s.timer=setInterval(tick,500);tick();
  }catch(e){if(s===session)finish(e.name==="NotAllowedError"?"Tab sharing was not granted. Try again in Chrome or Edge.":e.message)}
};
el("file").onchange=async e=>{
  const file=e.target.files[0];if(!file)return;
  const s=begin();if(!s)return;
  s.file=URL.createObjectURL(file);
  video.onerror=()=>{if(s===session)finish("The browser cannot decode this video.")};
  video.onloadedmetadata=()=>{
    if(s!==session)return;
    video.onseeked=()=>{
      if(s!==session)return;
      try{
        sample(video.currentTime);
        if(video.currentTime+.5>=video.duration){finish();return}
        video.currentTime+=.5;
      }catch(err){finish(err.message)}
    };
    video.currentTime=.01;
  };
  video.src=s.file;
};
function fit(jpg,w,h){
  const scale=Math.min(w/jpg.width,h/jpg.height);
  const width=jpg.width*scale,height=jpg.height*scale;
  return {x:(w-width)/2,y:(h-height)/2,w:width,h:height};
}
async function download(type){
  const n=Number(part.value), files=images.slice(n*100,n*100+100);
  const name="SlideNotes-"+String(n+1).padStart(3,"0");
  const pdf=type==="pdf"?new window.jspdf.jsPDF({orientation:"landscape",unit:"pt",format:[960,540]}):null;
  const ppt=pdf?null:new window.PptxGenJS();
  if(ppt)ppt.layout="LAYOUT_WIDE";
  for(const [i,data] of files.entries()){
    const img=new Image();img.src=data;await img.decode();
    if(pdf){
      if(i)pdf.addPage();
      const r=fit(img,960,540);pdf.addImage(data,"JPEG",r.x,r.y,r.w,r.h);
    }else ppt.addSlide().addImage({data,...fit(img,13.333333,7.5)});
  }
  if(pdf)pdf.save(name+".pdf");else await ppt.writeFile({fileName:name+".pptx"});
}
for(const type of ["pdf","ppt"])el(type).onclick=()=>download(type).catch(e=>message("Export failed. "+e.message));
