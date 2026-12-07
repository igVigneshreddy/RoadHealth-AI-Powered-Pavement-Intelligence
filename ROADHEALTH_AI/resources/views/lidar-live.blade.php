@php $hideFooter = true; @endphp
@extends('layouts.app')
@section('title', 'Live LiDAR Road Scanner HUD — RoadHealth AI')

@section('styles')
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
<style>
    body { background: #040507; overflow: hidden; }
    .hud-shell {
        position: relative;
        width: 100vw;
        height: calc(100vh - 73px);
        background: #020305;
        overflow: hidden;
        font-family: 'Inter', system-ui, sans-serif;
    }

    /* Main Live Viewport */
    .hud-stage {
        position: relative;
        width: 100%;
        height: 100%;
        display: flex;
        align-items: center;
        justify-content: center;
        background: radial-gradient(circle at center, #0e131b 0%, #030406 100%);
    }
    #hud-canvas {
        width: 100%;
        height: 100%;
        object-fit: contain;
        display: block;
    }
    #raw-video { display: none; }

    /* Top Telemetry Strip */
    .hud-topbar {
        position: absolute;
        top: 14px;
        left: 16px;
        z-index: 20;
        display: flex;
        align-items: center;
        gap: 10px;
        flex-wrap: wrap;
        background: rgba(8, 10, 14, 0.82);
        backdrop-filter: blur(10px);
        border: 1px solid rgba(255, 213, 0, 0.28);
        border-radius: 12px;
        padding: 8px 14px;
    }
    .hud-pill {
        display: flex;
        flex-direction: column;
        padding: 0 8px;
        border-right: 1px solid rgba(255,255,255,0.08);
    }
    .hud-pill:last-child { border-right: none; }
    .hud-k { font-size: 9px; font-weight: 800; letter-spacing: 0.08em; text-transform: uppercase; color: #9ca3af; }
    .hud-v { font-size: 14px; font-weight: 800; color: #fff; }

    /* Direction / Heading Banner (Top Center) */
    .hud-compass {
        position: absolute;
        top: 14px;
        left: 50%;
        transform: translateX(-50%);
        z-index: 20;
        display: flex;
        align-items: center;
        gap: 10px;
        background: rgba(8, 10, 14, 0.85);
        backdrop-filter: blur(10px);
        border: 1px solid rgba(34, 197, 94, 0.35);
        border-radius: 999px;
        padding: 6px 16px;
        color: #e5e7eb;
        font-size: 12px;
        font-weight: 700;
    }
    .compass-arrow {
        width: 22px; height: 22px;
        border-radius: 50%;
        background: rgba(34, 197, 94, 0.16);
        color: #22c55e;
        display: flex; align-items: center; justify-content: center;
        transition: transform 0.25s ease;
    }

    /* Small Dockable Corner Rectangle (Minimap + Heatmap + Direction Line) */
    .corner-dock {
        position: absolute;
        right: 16px;
        z-index: 25;
        width: 290px;
        background: rgba(8, 10, 14, 0.88);
        backdrop-filter: blur(12px);
        border: 1px solid rgba(255, 213, 0, 0.35);
        border-radius: 12px;
        overflow: hidden;
        box-shadow: 0 12px 32px rgba(0,0,0,0.65);
        transition: top 0.25s ease, bottom 0.25s ease;
    }
    .corner-dock.dock-top { top: 14px; bottom: auto; }
    .corner-dock.dock-bottom { bottom: 78px; top: auto; }

    .dock-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 6px 10px;
        background: rgba(255, 255, 255, 0.03);
        border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    }
    .dock-tabs { display: flex; gap: 4px; }
    .dock-tab {
        font-size: 10px;
        font-weight: 800;
        padding: 3px 8px;
        border-radius: 5px;
        border: none;
        cursor: pointer;
        background: rgba(255,255,255,0.06);
        color: #9ca3af;
    }
    .dock-tab.active { background: #FFD500; color: #000; }

    .dock-body {
        position: relative;
        width: 100%;
        height: 170px;
        background: #06080c;
    }
    #hud-minimap { width: 100%; height: 100%; }
    #hud-heatmap-img {
        width: 100%;
        height: 100%;
        object-fit: cover;
        display: none;
    }
    .dock-split {
        display: grid;
        grid-template-columns: 1fr 1fr;
        height: 100%;
    }
    .dock-footer {
        display: flex;
        justify-content: space-between;
        align-items: center;
        padding: 5px 10px;
        font-size: 10px;
        color: #9ca3af;
        border-top: 1px solid rgba(255,255,255,0.06);
    }

    /* Bottom Control Bar */
    .hud-controls {
        position: absolute;
        bottom: 14px;
        left: 50%;
        transform: translateX(-50%);
        z-index: 25;
        display: flex;
        align-items: center;
        gap: 8px;
        flex-wrap: wrap;
        justify-content: center;
        background: rgba(8, 10, 14, 0.88);
        backdrop-filter: blur(12px);
        border: 1px solid rgba(255,255,255,0.12);
        border-radius: 999px;
        padding: 8px 14px;
    }
    .hud-btn {
        border: none;
        border-radius: 999px;
        padding: 8px 14px;
        font-size: 12px;
        font-weight: 800;
        cursor: pointer;
        display: inline-flex;
        align-items: center;
        gap: 6px;
        transition: all 0.2s;
    }
    .btn-primary-y { background: #FFD500; color: #000; }
    .btn-primary-y:hover { background: #fde047; }
    .btn-dark { background: rgba(255,255,255,0.08); color: #fff; border: 1px solid rgba(255,255,255,0.12); }
    .btn-dark:hover { background: rgba(255,255,255,0.16); }
    .btn-rec { background: #ef4444; color: #fff; }
    .btn-rec.recording { animation: pulseRec 1.1s infinite; }
    @keyframes pulseRec { 0%, 100% { box-shadow: 0 0 0 0 rgba(239,68,68,0.65); } 50% { box-shadow: 0 0 0 10px rgba(239,68,68,0); } }

    .idle-banner {
        position: absolute;
        inset: 0;
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        gap: 12px;
        color: #9ca3af;
        text-align: center;
        padding: 24px;
        pointer-events: none;
    }
    .idle-banner h2 { color: #fff; font-size: 20px; font-weight: 800; margin: 0; }
    .idle-banner p { max-width: 480px; font-size: 13px; line-height: 1.5; margin: 0; }
</style>
@endsection

@section('content')
<div class="hud-shell">
    <!-- Main Video + LiDAR Composite Canvas -->
    <div class="hud-stage">
        <video id="raw-video" playsinline muted autoplay loop></video>
        <canvas id="hud-canvas" width="960" height="540"></canvas>
        <div class="idle-banner" id="idle-banner">
            <div style="font-size:36px;">📡</div>
            <h2>Live LiDAR 3D Road Scanner</h2>
            <p>Start your rear camera or load a road video to analyze pavement depth, color-code cracks &amp; potholes inside the road corridor, track heading direction, and record a LiDAR survey video.</p>
        </div>
    </div>

    <!-- Top-Left Real-Time Depth & PCI Telemetry -->
    <div class="hud-topbar">
        <div class="hud-pill">
            <span class="hud-k">Live PCI</span>
            <span class="hud-v" id="hud-pci" style="color:#10b981;">—</span>
        </div>
        <div class="hud-pill">
            <span class="hud-k">Condition</span>
            <span class="hud-v" id="hud-cond">Ready</span>
        </div>
        <div class="hud-pill">
            <span class="hud-k">3D Depth Dip</span>
            <span class="hud-v" id="hud-depth" style="color:#FFD500;">0.00 m</span>
        </div>
        <div class="hud-pill">
            <span class="hud-k">Distress</span>
            <span class="hud-v" id="hud-distress">0.0%</span>
        </div>
        <div class="hud-pill">
            <span class="hud-k">Latency</span>
            <span class="hud-v" id="hud-ms">—</span>
        </div>
        <div class="hud-pill">
            <span class="hud-k">Road Gate</span>
            <span class="hud-v" id="hud-gate" style="color:#10b981;">ROAD ONLY</span>
        </div>
    </div>

    <!-- Top-Center Live Direction of Movement & Heading -->
    <div class="hud-compass">
        <div class="compass-arrow" id="compass-arrow">▲</div>
        <span id="hud-heading-text">HEADING: N (0°)</span>
        <span style="color:#6b7280;">|</span>
        <span id="hud-speed-text" style="color:#FFD500;">0 km/h</span>
    </div>

    <!-- Small Dockable Corner Rectangle: Minimap + 3D Depth Heatmap + Direction Line -->
    <div class="corner-dock dock-bottom" id="corner-dock">
        <div class="dock-header">
            <div class="dock-tabs">
                <button type="button" class="dock-tab active" id="tab-minimap" onclick="setDockMode('minimap')">Minimap</button>
                <button type="button" class="dock-tab" id="tab-heatmap" onclick="setDockMode('heatmap')">3D Heatmap</button>
                <button type="button" class="dock-tab" id="tab-split" onclick="setDockMode('split')">Split</button>
            </div>
            <button type="button" class="dock-tab" id="btn-toggle-dock-pos" onclick="toggleDockPosition()" title="Move corner widget Top / Bottom">⬆ Top</button>
        </div>
        <div class="dock-body" id="dock-body">
            <div id="hud-minimap"></div>
            <img id="hud-heatmap-img" alt="Live 3D Depth & Damage Heatmap" />
        </div>
        <div class="dock-footer">
            <span id="dock-gps-label">GPS: Waiting...</span>
            <span style="color:#22c55e;font-weight:700;">● LiDAR Active</span>
        </div>
    </div>

    <!-- Bottom HUD Controls -->
    <div class="hud-controls">
        <button type="button" class="hud-btn btn-primary-y" id="btn-start-cam" onclick="startLiveCamera()">📷 Start Camera</button>
        <label class="hud-btn btn-dark" style="margin:0;">
            🎞 Load Road Video
            <input type="file" id="input-local-video" accept="video/*" style="display:none;" onchange="loadLocalVideo(this)" />
        </label>
        <button type="button" class="hud-btn btn-dark" id="btn-toggle-roadonly" onclick="toggleRoadOnly()" style="background:#10b981;color:#000;">🛣️ Road-Only: ON</button>
        <button type="button" class="hud-btn btn-dark" id="btn-toggle-ai" onclick="toggleAIScan()">⚡ Pause AI</button>
        <button type="button" class="hud-btn btn-rec" id="btn-record-hud" onclick="toggleRecording()">● Record Video</button>
        <a href="/upload" class="hud-btn btn-dark" style="text-decoration:none;">↩ Back</a>
    </div>
</div>
@endsection

@section('scripts')
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script>
const API_STREAM_URL = 'http://127.0.0.1:8001/lidar-stream-frame';
const videoEl   = document.getElementById('raw-video');
const canvasEl  = document.getElementById('hud-canvas');
const ctx       = canvasEl.getContext('2d');
const captureCv = document.createElement('canvas');
const captureCx = captureCv.getContext('2d');

let aiEnabled = true;
let roadOnlyView = true;
let isSendingFrame = false;
let latestOverlayImg = null;
let mediaStream = null;
let mediaRecorder = null;
let recordedChunks = [];
let currentHeading = 0;
let currentSpeedKmh = 0;
let gpsTrail = [];
let dockPos = 'bottom';
let dockMode = 'minimap';

// 1. Initialize Compact Dark Minimap with Direction Line
const miniMap = L.map('hud-minimap', { zoomControl: false, attributionControl: false }).setView([12.9716, 77.5946], 16);
L.tileLayer('https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png', { maxZoom: 19 }).addTo(miniMap);
const trailLine = L.polyline([], { color: '#22c55e', weight: 4, opacity: 0.9 }).addTo(miniMap);
const headingLine = L.polyline([], { color: '#FFD500', weight: 3, dashArray: '5,5' }).addTo(miniMap);
const posMarker = L.circleMarker([12.9716, 77.5946], { radius: 6, color: '#FFD500', fillColor: '#22c55e', fillOpacity: 1 }).addTo(miniMap);

function degToCardinal(deg) {
    const dirs = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'];
    return dirs[Math.round(((deg % 360) + 360) % 360 / 45) % 8];
}

function updateCompassUI(deg, speedKmh) {
    currentHeading = deg;
    currentSpeedKmh = speedKmh;
    document.getElementById('compass-arrow').style.transform = `rotate(${deg}deg)`;
    document.getElementById('hud-heading-text').textContent = `HEADING: ${degToCardinal(deg)} (${Math.round(deg)}°)`;
    document.getElementById('hud-speed-text').textContent = `${Math.round(speedKmh)} km/h`;
}

// Live GPS + Heading Watcher
if (navigator.geolocation) {
    navigator.geolocation.watchPosition(pos => {
        const lat = pos.coords.latitude;
        const lng = pos.coords.longitude;
        const hdg = (pos.coords.heading !== null && !isNaN(pos.coords.heading)) ? pos.coords.heading : currentHeading;
        const spd = (pos.coords.speed !== null && !isNaN(pos.coords.speed)) ? pos.coords.speed * 3.6 : 0;
        updateCompassUI(hdg, spd);

        gpsTrail.push([lat, lng]);
        if (gpsTrail.length > 120) gpsTrail.shift();
        trailLine.setLatLngs(gpsTrail);
        posMarker.setLatLng([lat, lng]);
        miniMap.panTo([lat, lng], { animate: true, duration: 0.4 });

        // Project 60m forward direction line on minimap
        const rad = hdg * Math.PI / 180.0;
        const dLat = 0.00055 * Math.cos(rad);
        const dLng = 0.00055 * Math.sin(rad) / Math.max(0.2, Math.cos(lat * Math.PI / 180.0));
        headingLine.setLatLngs([[lat, lng], [lat + dLat, lng + dLng]]);
        document.getElementById('dock-gps-label').textContent = `${lat.toFixed(4)}, ${lng.toFixed(4)}`;
    }, () => {
        document.getElementById('dock-gps-label').textContent = 'GPS: Simulated Corridor';
    }, { enableHighAccuracy: true, maximumAge: 1000 });
}

// Device compass fallback for stationary mobile phones
window.addEventListener('deviceorientation', e => {
    if (e.alpha !== null && !isNaN(e.alpha)) {
        updateCompassUI((360 - e.alpha) % 360, currentSpeedKmh);
    }
});

// Corner Dock Controls (Top/Bottom + Minimap/Heatmap/Split)
function toggleDockPosition() {
    const dock = document.getElementById('corner-dock');
    const btn = document.getElementById('btn-toggle-dock-pos');
    if (dockPos === 'bottom') {
        dockPos = 'top';
        dock.classList.remove('dock-bottom');
        dock.classList.add('dock-top');
        btn.textContent = '⬇ Bottom';
    } else {
        dockPos = 'bottom';
        dock.classList.remove('dock-top');
        dock.classList.add('dock-bottom');
        btn.textContent = '⬆ Top';
    }
}

function setDockMode(mode) {
    dockMode = mode;
    const body = document.getElementById('dock-body');
    const mapEl = document.getElementById('hud-minimap');
    const hmEl  = document.getElementById('hud-heatmap-img');
    ['minimap', 'heatmap', 'split'].forEach(k => {
        document.getElementById('tab-' + k).classList.toggle('active', k === mode);
    });
    body.classList.toggle('dock-split', mode === 'split');
    if (mode === 'minimap') {
        mapEl.style.display = 'block';
        hmEl.style.display  = 'none';
    } else if (mode === 'heatmap') {
        mapEl.style.display = 'none';
        hmEl.style.display  = 'block';
    } else {
        mapEl.style.display = 'block';
        hmEl.style.display  = 'block';
    }
    setTimeout(() => miniMap.invalidateSize(), 80);
}

// 2. Camera & Local Video Sources
async function startLiveCamera() {
    try {
        if (mediaStream) mediaStream.getTracks().forEach(t => t.stop());
        mediaStream = await navigator.mediaDevices.getUserMedia({
            video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 720 } },
            audio: false
        });
        videoEl.srcObject = mediaStream;
        await videoEl.play();
        document.getElementById('idle-banner').style.display = 'none';
    } catch (err) {
        alert('Camera unavailable (' + err.message + '). You can load any local road video using "Load Road Video" to test the Live LiDAR HUD!');
    }
}

function loadLocalVideo(input) {
    if (!input.files || !input.files[0]) return;
    if (mediaStream) {
        mediaStream.getTracks().forEach(t => t.stop());
        mediaStream = null;
    }
    videoEl.srcObject = null;
    videoEl.src = URL.createObjectURL(input.files[0]);
    videoEl.play();
    document.getElementById('idle-banner').style.display = 'none';
}

function toggleRoadOnly() {
    roadOnlyView = !roadOnlyView;
    const b = document.getElementById('btn-toggle-roadonly');
    if (b) {
        b.textContent = roadOnlyView ? '🛣️ Road-Only: ON' : '🛣️ Road-Only: OFF';
        b.style.background = roadOnlyView ? '#10b981' : 'rgba(20, 20, 24, 0.92)';
        b.style.color = roadOnlyView ? '#000' : '#fff';
    }
}

function toggleAIScan() {
    aiEnabled = !aiEnabled;
    document.getElementById('btn-toggle-ai').textContent = aiEnabled ? '⚡ Pause AI' : '▶ Resume AI';
}

// 3. Continuous Canvas Render Loop + Async AI LiDAR Frame Streaming
function drawLoop() {
    if (videoEl.readyState >= 2 && videoEl.videoWidth > 0) {
        if (canvasEl.width !== videoEl.videoWidth || canvasEl.height !== videoEl.videoHeight) {
            canvasEl.width = videoEl.videoWidth;
            canvasEl.height = videoEl.videoHeight;
        }
        if (aiEnabled && latestOverlayImg && latestOverlayImg.complete) {
            ctx.drawImage(latestOverlayImg, 0, 0, canvasEl.width, canvasEl.height);
        } else {
            ctx.drawImage(videoEl, 0, 0, canvasEl.width, canvasEl.height);
        }
    }
    requestAnimationFrame(drawLoop);
}
requestAnimationFrame(drawLoop);

async function streamNextFrame() {
    if (aiEnabled && !isSendingFrame && videoEl.readyState >= 2 && videoEl.videoWidth > 0) {
        isSendingFrame = true;
        try {
            const targetW = 480;
            const targetH = Math.max(180, Math.round(videoEl.videoHeight * (targetW / videoEl.videoWidth)));
            captureCv.width = targetW;
            captureCv.height = targetH;
            captureCx.drawImage(videoEl, 0, 0, targetW, targetH);

            const blob = await new Promise(resolve => captureCv.toBlob(resolve, 'image/jpeg', 0.78));
            if (blob) {
                const fd = new FormData();
                fd.append('file', blob, 'stream_frame.jpg');
                const resp = await fetch(`${API_STREAM_URL}?heading_deg=${encodeURIComponent(currentHeading)}&road_only_view=${roadOnlyView ? 'true' : 'false'}`, {
                    method: 'POST',
                    body: fd
                });
                if (resp.ok) {
                    const data = await resp.json();
                    if (data.overlay_frame) {
                        const img = new Image();
                        img.onload = () => { latestOverlayImg = img; };
                        img.src = data.overlay_frame;
                    }
                    if (data.heatmap_mini) {
                        document.getElementById('hud-heatmap-img').src = data.heatmap_mini;
                    }
                    const isRoadOk = data.is_road !== false;
                    const gateEl = document.getElementById('hud-gate');
                    if (gateEl) {
                        if (!isRoadOk) {
                            gateEl.textContent = data.photobomb_blocked ? 'PHOTOBOMB BLOCKED' : 'NOT A ROAD';
                            gateEl.style.color = '#ef4444';
                        } else if (data.photobomb_masked) {
                            gateEl.textContent = 'PEOPLE MASKED';
                            gateEl.style.color = '#f59e0b';
                        } else {
                            gateEl.textContent = 'ROAD ONLY';
                            gateEl.style.color = '#10b981';
                        }
                    }
                    const pci = data.pci_score ?? 100;
                    const pciEl = document.getElementById('hud-pci');
                    pciEl.textContent = isRoadOk ? `${pci}/100` : 'REJECTED';
                    pciEl.style.color = !isRoadOk ? '#ef4444' : (pci < 55 ? '#ef4444' : (pci < 75 ? '#f59e0b' : '#10b981'));
                    document.getElementById('hud-cond').textContent = isRoadOk ? `${data.condition} (${data.severity})` : (data.photobomb_blocked ? 'Photobombing!' : 'Not a Road');
                    const gf = data.geometric_features || {};
                    document.getElementById('hud-depth').textContent = `${(gf.max_depression_depth_m ?? 0).toFixed(2)} m`;
                    document.getElementById('hud-distress').textContent = `${(gf.total_3d_distress_pct ?? 0).toFixed(1)}%`;
                    document.getElementById('hud-ms').textContent = `${Math.round(data.processing_ms ?? 0)} ms`;
                }
            }
        } catch (e) {
            console.warn('LiDAR stream frame error:', e);
        } finally {
            isSendingFrame = false;
        }
    }
    setTimeout(streamNextFrame, 250);
}
streamNextFrame();

// 4. Record Composite LiDAR HUD Video (.webm download)
function toggleRecording() {
    const btn = document.getElementById('btn-record-hud');
    if (mediaRecorder && mediaRecorder.state === 'recording') {
        mediaRecorder.stop();
        btn.classList.remove('recording');
        btn.textContent = '● Record Video';
        return;
    }
    recordedChunks = [];
    const stream = canvasEl.captureStream(24);
    const mime = MediaRecorder.isTypeSupported('video/webm;codecs=vp9') ? 'video/webm;codecs=vp9' : 'video/webm';
    mediaRecorder = new MediaRecorder(stream, { mimeType: mime });
    mediaRecorder.ondataavailable = e => { if (e.data.size > 0) recordedChunks.push(e.data); };
    mediaRecorder.onstop = () => {
        const blob = new Blob(recordedChunks, { type: 'video/webm' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `roadhealth_lidar_hud_${Date.now()}.webm`;
        a.click();
    };
    mediaRecorder.start(500);
    btn.classList.add('recording');
    btn.textContent = '⏹ Stop & Save';
}
</script>
@endsection
