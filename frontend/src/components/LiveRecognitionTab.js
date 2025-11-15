import React, { useRef, useEffect, useState } from 'react';

export default function LiveRecognitionTab(){
  const videoRef = useRef(null);
  const wsRef = useRef(null);
  const captureIntervalRef = useRef(null);
  const [logs, setLogs] = useState([]);

  useEffect(()=>{
    wsRef.current = new WebSocket('ws://localhost:3001');
    wsRef.current.onmessage = (ev) => {
      try{
        const d = JSON.parse(ev.data);
        if(d.type === 'recognition'){
          setLogs(l => [JSON.stringify(d.payload), ...l].slice(0, 20));
        }
      }catch(e){console.error(e)}
    }
    return ()=>{
      if (wsRef.current) {
        try{ wsRef.current.close(); }catch(e){}
      }
      if (captureIntervalRef.current) {
        clearInterval(captureIntervalRef.current);
      }
      // stop video tracks
      if (videoRef.current && videoRef.current.srcObject){
        const tracks = videoRef.current.srcObject.getTracks();
        tracks.forEach(t=>t.stop());
      }
    };
  },[])

  const start = async () => {
    try{
      const stream = await navigator.mediaDevices.getUserMedia({ video: true });
      if (!videoRef.current) return;
      videoRef.current.srcObject = stream;

      // Wait for video metadata so videoWidth/videoHeight are available
      await new Promise((resolve) => {
        if (videoRef.current.readyState >= 1 && videoRef.current.videoWidth > 0) {
          resolve(true);
        } else {
          const onLoaded = () => {
            videoRef.current.removeEventListener('loadedmetadata', onLoaded);
            resolve(true);
          };
          videoRef.current.addEventListener('loadedmetadata', onLoaded);
        }
      });

      videoRef.current.play();

      // capture frames at ~1 fps
      captureIntervalRef.current = setInterval(async ()=>{
        try{
          if (!videoRef.current) return;
          const w = videoRef.current.videoWidth || videoRef.current.clientWidth;
          const h = videoRef.current.videoHeight || videoRef.current.clientHeight;
          if (!w || !h) return; // video not ready
          const canvas = document.createElement('canvas');
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext('2d');
          ctx.drawImage(videoRef.current,0,0,w,h);
          const data = canvas.toDataURL('image/jpeg', 0.7);
          if (wsRef.current && wsRef.current.readyState === 1) {
            wsRef.current.send(JSON.stringify({ type: 'frame', image: data }));
          }
        }catch(e){console.error('capture error', e)}
      }, 1000);
    }catch(e){
      console.error('Could not start video stream', e);
    }
  }

  return (
    <div className="videoWrap">
      <div className="videoBox">
        <video ref={videoRef} style={{ width: '100%', height: '100%', background: '#000' }} />
      </div>
      <div className="controls">
        <button className="btn" onClick={start}>Start Live</button>
      </div>
      <div style={{ maxHeight: 200, overflow: 'auto', marginTop: 12 }}>
        <h4>Recognition Events</h4>
        <ul>
          {logs.map((l,i)=>(<li key={i}><pre style={{whiteSpace:'pre-wrap'}}>{l}</pre></li>))}
        </ul>
      </div>
    </div>
  )
}
