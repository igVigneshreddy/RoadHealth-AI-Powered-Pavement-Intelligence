@php $hideFooter = true; @endphp
@extends('layouts.app')
@section('title', 'Upload & Analyze Road Media')

@section('styles')
<style>
    body { background: #050505; overflow: hidden; }
    .upload-layout { display: flex; height: calc(100vh - 73px); }

    /* Sidebar */
    .sidebar { width: 220px; min-width: 220px; background: #0a0a0a; border-right: 1px solid rgba(255,255,255,0.06); display: flex; flex-direction: column; flex-shrink: 0; }
    .sidebar-nav { padding: 12px 10px; flex-grow: 1; display: flex; flex-direction: column; gap: 2px; overflow-y: auto; }
    .nav-item { display: flex; align-items: center; gap: 10px; padding: 10px 12px; color: #9ca3af; font-size: 13px; font-weight: 500; border-radius: 8px; transition: all 0.2s; cursor: pointer; }
    .nav-item:hover { background: rgba(255,255,255,0.05); color: white; }
    .nav-item.active { background: rgba(255,213,0,0.12); color: #FFD500; font-weight: 700; }
    .nav-item svg { width: 18px; height: 18px; flex-shrink: 0; }
    .nav-badge { margin-left: auto; background: #FFD500; color: black; font-size: 9px; font-weight: 800; padding: 2px 6px; border-radius: 10px; }
    .nav-divider { height: 1px; background: rgba(255,255,255,0.05); margin: 6px 10px; }

    /* Main content */
    .main-area { flex-grow: 1; display: flex; flex-direction: column; overflow: hidden; }
    .topbar { height: 64px; border-bottom: 1px solid rgba(255,255,255,0.05); display: flex; align-items: center; padding: 0 32px; background: #0a0a0a; flex-shrink: 0; gap: 12px; }
    .topbar h2 { color: white; font-size: 18px; font-weight: 700; }
    .topbar-sub { color: #6b7280; font-size: 13px; }

    .upload-content { flex-grow: 1; overflow-y: auto; padding: 36px; display: flex; gap: 32px; align-items: flex-start; }

    /* Upload Card */
    .upload-card { flex: 1; background: #0a0a0a; border: 1px solid rgba(255,255,255,0.06); border-radius: 16px; padding: 32px; display: flex; flex-direction: column; gap: 22px; }
    .card-title { font-size: 18px; font-weight: 800; color: white; display: flex; align-items: center; gap: 10px; }
    .card-title svg { width: 22px; height: 22px; color: #FFD500; }

    /* Drop zone */
    .drop-zone { border: 2px dashed rgba(255,213,0,0.25); border-radius: 12px; padding: 36px 20px; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; cursor: pointer; transition: all 0.3s; position: relative; background: rgba(255,213,0,0.01); min-height: 180px; }
    .drop-zone:hover, .drop-zone.drag-over { border-color: #FFD500; background: rgba(255,213,0,0.04); }
    .drop-zone input[type=file] { position: absolute; inset: 0; opacity: 0; cursor: pointer; width: 100%; height: 100%; }
    .drop-icon { width: 44px; height: 44px; color: #FFD500; }
    .drop-title { color: white; font-size: 15px; font-weight: 700; }
    .drop-sub { color: #6b7280; font-size: 12px; text-align: center; }
    .drop-formats { display: flex; gap: 6px; margin-top: 4px; flex-wrap: wrap; justify-content: center; }
    .format-badge { background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1); border-radius: 4px; padding: 2px 7px; font-size: 10px; color: #9ca3af; font-weight: 600; }

    /* Camera / Record Zone */
    .camera-zone-card { border: 1px dashed rgba(255,213,0,0.4); border-radius: 12px; background: rgba(255,213,0,0.04); display: flex; flex-direction: column; align-items: center; justify-content: center; cursor: pointer; transition: all 0.25s; padding: 28px 20px; text-align: center; gap: 8px; }
    .camera-zone-card:hover { border-color: #FFD500; background: rgba(255,213,0,0.08); transform: translateY(-2px); }

    /* Mode Selection Modal / Choice Bar */
    .choice-modal-overlay { position: fixed; inset: 0; background: rgba(0,0,0,0.85); backdrop-filter: blur(8px); display: none; align-items: center; justify-content: center; z-index: 10000; }
    .choice-modal-overlay.active { display: flex; }
    .choice-card { background: #111; border: 1px solid rgba(255,255,255,0.1); border-radius: 16px; padding: 28px; width: 90%; max-width: 480px; text-align: center; box-shadow: 0 25px 50px rgba(0,0,0,0.8); }
    .choice-options { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-top: 20px; }
    .choice-btn { background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.1); border-radius: 12px; padding: 24px 16px; display: flex; flex-direction: column; align-items: center; gap: 10px; color: white; cursor: pointer; transition: all 0.2s; }
    .choice-btn:hover { background: rgba(255,213,0,0.12); border-color: #FFD500; transform: translateY(-2px); }
    .choice-btn svg { width: 36px; height: 36px; color: #FFD500; }
    .choice-btn-title { font-size: 15px; font-weight: 700; }
    .choice-btn-desc { font-size: 11px; color: #9ca3af; }

    /* Live Camera & Recorder Viewfinder */
    .viewfinder-modal { position: fixed; inset: 0; background: rgba(0,0,0,0.92); backdrop-filter: blur(10px); display: none; flex-direction: column; align-items: center; justify-content: center; z-index: 10001; padding: 20px; }
    .viewfinder-modal.active { display: flex; }
    .viewfinder-box { background: #000; border: 1px solid rgba(255,255,255,0.15); border-radius: 16px; overflow: hidden; width: 100%; max-width: 580px; position: relative; box-shadow: 0 25px 60px rgba(0,0,0,0.9); }
    .viewfinder-video { width: 100%; height: 360px; object-fit: cover; background: #000; }
    .viewfinder-controls { padding: 18px 24px; background: #111; display: flex; align-items: center; justify-content: space-between; border-top: 1px solid rgba(255,255,255,0.08); }
    .rec-indicator { display: none; align-items: center; gap: 8px; font-size: 13px; font-weight: 700; color: #ef4444; }
    .rec-indicator.active { display: flex; }
    .rec-dot { width: 12px; height: 12px; border-radius: 50%; background: #ef4444; animation: pulse 1s infinite; }
    @keyframes pulse { 0% { opacity: 1; transform: scale(1); } 50% { opacity: 0.4; transform: scale(1.2); } 100% { opacity: 1; transform: scale(1); } }

    /* Previews */
    #preview-box { display: none; flex-direction: column; gap: 14px; background: rgba(255,255,255,0.02); border: 1px solid rgba(255,255,255,0.08); border-radius: 12px; padding: 16px; }
    .preview-header { display: flex; justify-content: space-between; align-items: center; }
    .preview-badge { background: rgba(255,213,0,0.15); color: #FFD500; font-size: 11px; font-weight: 800; padding: 4px 10px; border-radius: 20px; }
    .photo-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); gap: 10px; margin-top: 8px; }
    .photo-thumb-card { position: relative; border-radius: 8px; overflow: hidden; border: 1px solid rgba(255,255,255,0.15); height: 85px; }
    .photo-thumb-card img { width: 100%; height: 100%; object-fit: cover; }
    .btn-remove-thumb { position: absolute; top: 4px; right: 4px; width: 22px; height: 22px; border-radius: 50%; background: rgba(0,0,0,0.7); border: none; color: white; font-size: 11px; cursor: pointer; display: flex; align-items: center; justify-content: center; }
    .btn-remove-thumb:hover { background: #ef4444; }
    .btn-add-more-photos { background: rgba(255,213,0,0.1); border: 1px dashed rgba(255,213,0,0.5); color: #FFD500; border-radius: 8px; height: 85px; display: flex; flex-direction: column; align-items: center; justify-content: center; font-size: 11px; font-weight: 700; cursor: pointer; gap: 4px; transition: all 0.2s; }
    .btn-add-more-photos:hover { background: rgba(255,213,0,0.2); }

    /* Video preview */
    #video-preview-wrap { display: none; width: 100%; border-radius: 8px; overflow: hidden; border: 1px solid rgba(255,255,255,0.1); background: #000; }
    #video-preview-player { width: 100%; max-height: 260px; object-fit: contain; }

    /* Form controls */
    .form-label { font-size: 12px; font-weight: 700; color: #9ca3af; text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 6px; display: block; }
    .form-input { width: 100%; background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.1); border-radius: 8px; padding: 12px 16px; color: white; font-size: 14px; outline: none; transition: border-color 0.2s; font-family: 'Inter', sans-serif; }
    .form-input:focus { border-color: rgba(255,213,0,0.4); }
    .form-input::placeholder { color: #4b5563; }

    /* Submit button */
    .btn-analyze { width: 100%; background: #FFD500; color: black; border: none; border-radius: 8px; padding: 15px; font-size: 15px; font-weight: 800; cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 10px; transition: all 0.2s; letter-spacing: 0.02em; }
    .btn-analyze:hover { background: #facc15; transform: translateY(-1px); box-shadow: 0 8px 24px rgba(255,213,0,0.25); }
    .btn-analyze:disabled { opacity: 0.4; cursor: not-allowed; transform: none; box-shadow: none; }
    .btn-analyze svg { width: 20px; height: 20px; }

    /* Error alert */
    .error-alert { background: rgba(239,68,68,0.1); border: 1px solid rgba(239,68,68,0.3); border-radius: 8px; padding: 12px 16px; color: #ef4444; font-size: 13px; font-weight: 600; }

    /* Info panel */
    .info-panel { width: 330px; display: flex; flex-direction: column; gap: 20px; flex-shrink: 0; }
    .info-card { background: #0a0a0a; border: 1px solid rgba(255,255,255,0.06); border-radius: 12px; padding: 22px; }
    .info-card-title { font-size: 14px; font-weight: 700; color: white; margin-bottom: 14px; display: flex; align-items: center; gap: 8px; }
    .info-card-title svg { width: 16px; height: 16px; color: #FFD500; }

    .how-steps { display: flex; flex-direction: column; gap: 12px; }
    .step { display: flex; gap: 12px; align-items: flex-start; }
    .step-num { width: 24px; height: 24px; border-radius: 50%; background: rgba(255,213,0,0.1); border: 1px solid rgba(255,213,0,0.3); color: #FFD500; font-size: 11px; font-weight: 800; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
    .step-text { font-size: 13px; color: #9ca3af; line-height: 1.4; }
    .step-text strong { color: white; }

    .detect-list { display: flex; flex-direction: column; gap: 8px; }
    .detect-item { display: flex; align-items: center; gap: 10px; font-size: 13px; color: #d1d5db; }
    .detect-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }

    /* Loading overlay */
    .loading-overlay { position: fixed; inset: 0; background: rgba(0,0,0,0.92); backdrop-filter: blur(8px); display: none; align-items: center; justify-content: center; z-index: 10002; flex-direction: column; gap: 24px; }
    .loading-overlay.active { display: flex; }
    .loading-spinner { width: 64px; height: 64px; border: 3px solid rgba(255,213,0,0.2); border-top-color: #FFD500; border-radius: 50%; animation: spin 1s linear infinite; }
    @keyframes spin { to { transform: rotate(360deg); } }
    .loading-title { color: white; font-size: 20px; font-weight: 800; }
    .loading-sub { color: #9ca3af; font-size: 14px; text-align: center; }

    /* Map Styles */
    #upload-map { height: 220px; width: 100%; border-radius: 8px; border: 1px solid rgba(255,255,255,0.1); margin-top: 8px; }

    /* Custom Alert Modal */
    .custom-modal-overlay { position: fixed; top: 0; left: 0; width: 100vw; height: 100vh; background: rgba(0, 0, 0, 0.7); backdrop-filter: blur(8px); display: flex; align-items: center; justify-content: center; opacity: 0; pointer-events: none; transition: opacity 0.25s ease; z-index: 9999; }
    .custom-modal-overlay.active { opacity: 1; pointer-events: auto; }
    .custom-modal-content { background: rgba(15, 15, 15, 0.95); border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 16px; padding: 32px; width: 90%; max-width: 420px; text-align: center; box-shadow: 0 20px 40px rgba(0,0,0,0.6); }
    .modal-icon { width: 56px; height: 56px; border-radius: 50%; background: rgba(239, 68, 68, 0.1); border: 1px solid rgba(239, 68, 68, 0.25); display: flex; align-items: center; justify-content: center; margin: 0 auto 20px; }
    .modal-icon svg { width: 28px; height: 28px; color: #ef4444; }
    .custom-modal-content h3 { color: white; font-size: 18px; font-weight: 800; margin-bottom: 10px; }
    .custom-modal-content p { color: #9ca3af; font-size: 13px; line-height: 1.6; margin-bottom: 24px; }
    .modal-btn-confirm { width: 100%; background: #ef4444; border: none; color: white; border-radius: 8px; padding: 12px 0; font-size: 13px; font-weight: 700; cursor: pointer; }
    .modal-btn-confirm:hover { background: #dc2626; }
</style>
<link rel="stylesheet" href="https://unpkg.com/leaflet/dist/leaflet.css" />
@endsection

@section('content')
<div class="upload-layout">
    @include('partials.sidebar')

    <!-- Main -->
    <main class="main-area">
        <div class="topbar">
            <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" style="width:20px;height:20px;color:#FFD500;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-8l-4-4m0 0L8 8m4-4v12"></path></svg>
            <h2>Road Health Scanner</h2>
            <span class="topbar-sub">— AI Image & Video Analysis</span>
        </div>

        <div class="upload-content">
            <!-- Upload Form Card -->
            <div class="upload-card">
                <div class="card-title">
                    <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 3v2m6-2v2M9 19v2m6-2v2M5 9H3m2 6H3m18-6h-2m2 6h-2M7 19h10a2 2 0 002-2V7a2 2 0 00-2-2H7a2 2 0 00-2 2v10a2 2 0 002 2zM9 9h6v6H9V9z"></path></svg>
                    Pavement Distress Scanner
                </div>

                @if($errors->has('ai'))
                    <div class="error-alert">
                        ⚠️ {{ $errors->first('ai') }}
                    </div>
                @endif
                @if($errors->has('road_image') || $errors->has('road_video'))
                    <div class="error-alert">
                        {{ $errors->first('road_image') ?? $errors->first('road_video') }}
                    </div>
                @endif

                <form id="upload-form" method="POST" action="{{ route('analyze') }}" enctype="multipart/form-data">
                    @csrf

                    <!-- Step 1: Location -->
                    <div style="display: flex; flex-direction: column; gap: 8px; margin-bottom: 20px;">
                        <label class="form-label" style="font-size: 13px; font-weight: 700; color: #FFD500;">Step 1: Pin Location</label>
                        <p style="font-size: 11px; color: #9ca3af; margin-top: -4px;">Pin the defect location on the map, or use live camera/record to pin automatically.</p>
                        <div style="display: flex; gap: 8px;">
                            <input type="text" class="form-input" id="location-search" placeholder="E.g., MG Road, Ward 12" style="flex-grow: 1;">
                            <button type="button" id="btn-search-loc" style="background: rgba(255,255,255,0.1); border: 1px solid rgba(255,255,255,0.2); color: white; border-radius: 8px; padding: 0 16px; cursor: pointer; transition: background 0.2s;">Search</button>
                        </div>
                        <div id="upload-map"></div>
                        <input type="hidden" name="latitude" id="latitude">
                        <input type="hidden" name="longitude" id="longitude">
                        <input type="hidden" name="location" id="location" value="Unknown Location">
                    </div>

                    <!-- Step 2: Media Selection -->
                    <label class="form-label" style="font-size: 13px; font-weight: 700; color: #FFD500; margin-bottom: 8px; display: block;">Step 2: Choose Photo or Video</label>
                    
                    <div id="upload-actions-wrap" style="display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 20px;">
                        <!-- Drop Zone for Both Photos & Videos -->
                        <div class="drop-zone" id="drop-zone">
                            <input type="file" id="media-file-input" accept="image/*,video/*" multiple>
                            <svg class="drop-icon" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M7 16a4 4 0 01-.88-7.903A5 5 0 1115.9 6L16 6a5 5 0 011 9.9M15 13l-3-3m0 0l-3 3m3-3v12"></path></svg>
                            <div class="drop-title">Upload Video or Photos</div>
                            <div class="drop-sub">Drag & drop or browse files</div>
                            <div class="drop-formats">
                                <span class="format-badge">📸 JPG, PNG, WEBP</span>
                                <span class="format-badge">🎥 MP4, MOV, WEBM</span>
                            </div>
                        </div>

                        <!-- Camera / Record Zone -->
                        <div class="camera-zone-card" id="btn-open-camera-modal">
                            <svg fill="none" stroke="#FFD500" viewBox="0 0 24 24" style="width: 38px; height: 38px; margin-bottom: 6px;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 9a2 2 0 012-2h.93a2 2 0 001.664-.89l.812-1.22A2 2 0 0110.07 4h3.86a2 2 0 011.664.89l.812 1.22A2 2 0 0018.07 7H19a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2V9z"></path><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 13a3 3 0 11-6 0 3 3 0 016 0z"></path></svg>
                            <div style="color: white; font-weight: 800; font-size: 15px;">Camera / Record</div>
                            <div style="color: #9ca3af; font-size: 11px;">Click to take Photo or record Video</div>
                            <span style="background: rgba(255,213,0,0.15); color: #FFD500; font-size: 10px; font-weight: 700; padding: 3px 8px; border-radius: 12px; margin-top: 4px;">Live Auto-GPS</span>
                        </div>
                    </div>

                    <!-- Media Preview Box -->
                    <div id="preview-box">
                        <div class="preview-header">
                            <div style="display: flex; align-items: center; gap: 8px;">
                                <span class="preview-badge" id="preview-type-badge">Media Selected</span>
                                <span id="preview-meta-info" style="font-size: 12px; color: #9ca3af;"></span>
                            </div>
                            <button type="button" id="btn-clear-media" style="background:transparent; border:1px solid rgba(255,255,255,0.1); color:#ef4444; padding:5px 10px; border-radius:6px; font-size:11px; cursor:pointer; font-weight:600;">✕ Reset</button>
                        </div>

                        <!-- Video Player Preview -->
                        <div id="video-preview-wrap">
                            <video id="video-preview-player" controls playsinline></video>
                        </div>

                        <!-- Photo Gallery Preview (supports multiple pictures) -->
                        <div id="photo-preview-wrap">
                            <div class="photo-grid" id="photo-grid"></div>
                        </div>
                    </div>

                    <!-- Hidden Form Inputs for files submission -->
                    <div id="hidden-file-inputs" style="display: none;"></div>

                    <!-- Submit Button -->
                    <button type="submit" class="btn-analyze" id="btn-analyze" disabled style="margin-top: 8px;">
                        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 10V3L4 14h7v7l9-11h-7z"></path></svg>
                        Run AI Analysis
                    </button>
                </form>
            </div>

            <!-- Info Panel -->
            <div class="info-panel">
                <!-- How it works -->
                <div class="info-card">
                    <div class="info-card-title">
                        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 10V3L4 14h7v7l9-11h-7z"></path></svg>
                        How It Works
                    </div>
                    <div class="how-steps">
                        <div class="step">
                            <div class="step-num">1</div>
                            <div class="step-text"><strong>Photo or Video:</strong> Snap single/multi photos, or record a video pass</div>
                        </div>
                        <div class="step">
                            <div class="step-num">2</div>
                            <div class="step-text"><strong>AI Vision Scan:</strong> Detects potholes, alligator cracks, ravelling</div>
                        </div>
                        <div class="step">
                            <div class="step-num">3</div>
                            <div class="step-text"><strong>PCI Severity Score:</strong> ASTM D6433 standard (0-100 rating)</div>
                        </div>
                        <div class="step">
                            <div class="step-num">4</div>
                            <div class="step-text"><strong>Work Order Dispatch:</strong> Immediate maintenance crew alerts</div>
                        </div>
                    </div>
                </div>

                <!-- What gets detected -->
                <div class="info-card">
                    <div class="info-card-title">
                        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"></path></svg>
                        AI Distress Detection
                    </div>
                    <div class="detect-list">
                        <div class="detect-item"><div class="detect-dot" style="background:#ef4444;"></div>Potholes & Cavities</div>
                        <div class="detect-item"><div class="detect-dot" style="background:#f59e0b;"></div>Alligator / Fatigue Cracking</div>
                        <div class="detect-item"><div class="detect-dot" style="background:#f59e0b;"></div>Longitudinal Cracks</div>
                        <div class="detect-item"><div class="detect-dot" style="background:#6b7280;"></div>Transverse Cracks</div>
                        <div class="detect-item"><div class="detect-dot" style="background:#3b82f6;"></div>Surface Wear & Ravelling</div>
                        <div class="detect-item"><div class="detect-dot" style="background:#8b5cf6;"></div>Utility Cut Patches</div>
                    </div>
                </div>
            </div>
        </div>
    </main>
</div>

<!-- Camera Mode Selection Modal (Photo or Video Choice) -->
<div class="choice-modal-overlay" id="choice-modal">
    <div class="choice-card">
        <h3 style="color:white; font-size:18px; font-weight:800; margin-bottom:6px;">Choose Capture Mode</h3>
        <p style="color:#9ca3af; font-size:13px;">Would you like to take photos or record a video pass?</p>
        <div class="choice-options">
            <div class="choice-btn" id="btn-select-photo-mode">
                <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 9a2 2 0 012-2h.93a2 2 0 001.664-.89l.812-1.22A2 2 0 0110.07 4h3.86a2 2 0 011.664.89l.812 1.22A2 2 0 0018.07 7H19a2 2 0 012 2v9a2 2 0 01-2 2H5a2 2 0 01-2-2V9z"></path><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 13a3 3 0 11-6 0 3 3 0 016 0z"></path></svg>
                <div class="choice-btn-title">📸 Take Photo</div>
                <div class="choice-btn-desc">Capture one or multiple road photos</div>
            </div>
            <div class="choice-btn" id="btn-select-video-mode">
                <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15 10l4.553-2.276A1 1 0 0121 8.618v6.764a1 1 0 01-1.447.894L15 14M5 18h8a2 2 0 002-2V8a2 2 0 00-2-2H5a2 2 0 00-2 2v8a2 2 0 002 2z"></path></svg>
                <div class="choice-btn-title">🎥 Record Video</div>
                <div class="choice-btn-desc">One-click video survey recording</div>
            </div>
        </div>
        <button type="button" onclick="document.getElementById('choice-modal').classList.remove('active')" style="margin-top:20px; background:transparent; border:none; color:#6b7280; font-size:12px; cursor:pointer;">Cancel</button>
    </div>
</div>

<!-- Live Viewfinder Modal for Camera & Video Recording with Real-Time LiDAR 3D -->
<div class="viewfinder-modal" id="viewfinder-modal">
    <div class="viewfinder-box" style="position:relative;">
        <video id="live-stream-player" class="viewfinder-video" autoplay playsinline muted style="display:none;"></video>
        <canvas id="viewfinder-lidar-canvas" class="viewfinder-video" style="display:block; width:100%; height:100%; object-fit:contain;"></canvas>
        <canvas id="snapshot-canvas" style="display:none;"></canvas>

        <!-- Real-Time LiDAR 3D Depth / Crack / Pothole HUD -->
        <div id="vf-lidar-hud" style="position:absolute; top:12px; left:12px; display:flex; flex-wrap:wrap; gap:6px; z-index:5;">
            <div style="background:rgba(10,10,14,0.85); border:1px solid rgba(255,255,255,0.14); border-radius:8px; padding:4px 8px;">
                <div style="font-size:9px; color:#9ca3af; font-weight:700;">PCI</div>
                <div id="vf-pci" style="font-size:12px; color:#10b981; font-weight:800;">--/100</div>
            </div>
            <div style="background:rgba(10,10,14,0.85); border:1px solid rgba(255,255,255,0.14); border-radius:8px; padding:4px 8px;">
                <div style="font-size:9px; color:#9ca3af; font-weight:700;">DEPTH</div>
                <div id="vf-depth" style="font-size:12px; color:#38bdf8; font-weight:800;">0.00 m</div>
            </div>
            <div style="background:rgba(10,10,14,0.85); border:1px solid rgba(255,255,255,0.14); border-radius:8px; padding:4px 8px;">
                <div style="font-size:9px; color:#9ca3af; font-weight:700;">CRACKS</div>
                <div id="vf-cracks" style="font-size:12px; color:#eab308; font-weight:800;">0.0 cm</div>
            </div>
            <div style="background:rgba(10,10,14,0.85); border:1px solid rgba(255,255,255,0.14); border-radius:8px; padding:4px 8px;">
                <div style="font-size:9px; color:#9ca3af; font-weight:700;">POTHOLES</div>
                <div id="vf-potholes" style="font-size:12px; color:#ef4444; font-weight:800;">0</div>
            </div>
            <div style="background:rgba(10,10,14,0.85); border:1px solid rgba(255,255,255,0.14); border-radius:8px; padding:4px 8px;">
                <div style="font-size:9px; color:#9ca3af; font-weight:700;">ROAD GATE</div>
                <div id="vf-gate-status" style="font-size:12px; color:#10b981; font-weight:800;">ROAD ONLY</div>
            </div>
        </div>
        <div id="vf-hm-box" style="position:absolute; bottom:74px; right:12px; width:150px; background:rgba(10,10,14,0.88); border:1px solid rgba(255,213,0,0.45); border-radius:8px; overflow:hidden; display:none; z-index:5;">
            <div style="font-size:9px; font-weight:800; color:#FFD500; padding:2px 6px;">3D DEPTH HEATMAP</div>
            <img id="vf-hm-img" src="" alt="3D Depth" style="width:100%; height:85px; object-fit:cover; display:block;" />
        </div>
        
        <div class="viewfinder-controls">
            <div style="display: flex; align-items: center; gap: 10px;">
                <div class="rec-indicator" id="rec-indicator">
                    <div class="rec-dot"></div>
                    <span id="rec-timer">00:00</span>
                </div>
                <span id="viewfinder-mode-label" style="font-size: 13px; color: #9ca3af; font-weight: 600;">Camera Ready</span>
            </div>

            <!-- Action buttons -->
            <div style="display: flex; gap: 10px; align-items: center;">
                <button type="button" id="btn-vf-toggle-roadonly" style="background:#10b981; color:#000; border:none; border-radius:30px; padding:8px 14px; font-weight:800; font-size:12px; cursor:pointer;">
                    🛣️ Road-Only: ON
                </button>
                <button type="button" id="btn-vf-toggle-lidar" style="background:#FFD500; color:#000; border:none; border-radius:30px; padding:8px 14px; font-weight:800; font-size:12px; cursor:pointer;">
                    ⚡ LiDAR 3D: ON
                </button>
                <!-- Photo Snap Button -->
                <button type="button" id="btn-snap-photo" style="background:#FFD500; color:black; border:none; border-radius:30px; padding:10px 22px; font-weight:800; font-size:13px; cursor:pointer; display:none; align-items:center; gap:6px;">
                    📸 Snap Photo
                </button>

                <!-- Video Record Button -->
                <button type="button" id="btn-toggle-record" style="background:#ef4444; color:white; border:none; border-radius:30px; padding:10px 22px; font-weight:800; font-size:13px; cursor:pointer; display:none; align-items:center; gap:6px;">
                    🔴 Start Recording
                </button>

                <button type="button" id="btn-close-viewfinder" style="background:rgba(255,255,255,0.1); color:white; border:none; border-radius:30px; padding:10px 18px; font-weight:700; font-size:12px; cursor:pointer;">
                    Close
                </button>
            </div>
        </div>
    </div>
</div>

<!-- Loading Overlay -->
<div class="loading-overlay" id="loading-overlay">
    <div class="loading-spinner"></div>
    <div class="loading-title">AI Processing Road Media...</div>
    <div class="loading-sub">Running computer vision & ASTM D6433 PCI analysis</div>
</div>

<!-- Custom Error Modal -->
<div class="custom-modal-overlay" id="error-modal">
    <div class="custom-modal-content">
        <div class="modal-icon">
            <svg fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z"></path></svg>
        </div>
        <h3 id="error-modal-title">Notice</h3>
        <p id="error-modal-message"></p>
        <button class="modal-btn-confirm" onclick="document.getElementById('error-modal').classList.remove('active')">Got It</button>
    </div>
</div>

<script src="https://unpkg.com/leaflet/dist/leaflet.js"></script>
<script>
function showCustomAlert(title, message) {
    document.getElementById('error-modal-title').innerText = title;
    document.getElementById('error-modal-message').innerHTML = message;
    document.getElementById('error-modal').classList.add('active');
}

// Media State Management
let capturedPhotos = []; // Array of { file: Blob/File, url: string }
let capturedVideo = null; // { file: Blob/File, url: string }
let currentMediaMode = null; // 'photo' | 'video'

let mediaStream = null;
let mediaRecorder = null;
let recordedChunks = [];
let recordInterval = null;
let recordSeconds = 0;

const dropZone = document.getElementById('drop-zone');
const mediaFileInput = document.getElementById('media-file-input');
const previewBox = document.getElementById('preview-box');
const previewTypeBadge = document.getElementById('preview-type-badge');
const previewMetaInfo = document.getElementById('preview-meta-info');
const videoPreviewWrap = document.getElementById('video-preview-wrap');
const videoPreviewPlayer = document.getElementById('video-preview-player');
const photoPreviewWrap = document.getElementById('photo-preview-wrap');
const photoGrid = document.getElementById('photo-grid');
const btnClearMedia = document.getElementById('btn-clear-media');
const btnAnalyze = document.getElementById('btn-analyze');
const uploadForm = document.getElementById('upload-form');
const hiddenInputs = document.getElementById('hidden-file-inputs');

const choiceModal = document.getElementById('choice-modal');
const viewfinderModal = document.getElementById('viewfinder-modal');
const liveStreamPlayer = document.getElementById('live-stream-player');
const snapshotCanvas = document.getElementById('snapshot-canvas');
const btnSnapPhoto = document.getElementById('btn-snap-photo');
const btnToggleRecord = document.getElementById('btn-toggle-record');
const btnCloseViewfinder = document.getElementById('btn-close-viewfinder');
const recIndicator = document.getElementById('rec-indicator');
const recTimer = document.getElementById('rec-timer');
const viewfinderModeLabel = document.getElementById('viewfinder-mode-label');

// Step 1: Leaflet Map Setup
var map = L.map('upload-map').setView([28.6139, 77.2090], 11);
var marker = null;

L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '&copy; OpenStreetMap contributors'
}).addTo(map);

if (navigator.geolocation) {
    navigator.geolocation.getCurrentPosition(function(position) {
        map.setView([position.coords.latitude, position.coords.longitude], 13);
    });
}

map.on('click', function(e) {
    var lat = e.latlng.lat;
    var lng = e.latlng.lng;
    if (marker) map.removeLayer(marker);
    marker = L.marker([lat, lng]).addTo(map);
    document.getElementById('latitude').value = lat;
    document.getElementById('longitude').value = lng;
    if(document.getElementById('location').value === "Unknown Location" && document.getElementById('location-search').value === "") {
        document.getElementById('location').value = lat.toFixed(4) + ", " + lng.toFixed(4);
    }
});

// Location Search
document.getElementById('btn-search-loc').addEventListener('click', searchLocation);
document.getElementById('location-search').addEventListener('keypress', function(e) {
    if (e.key === 'Enter') {
        e.preventDefault();
        searchLocation();
    }
});

function searchLocation() {
    var query = document.getElementById('location-search').value;
    if (!query) return;
    var btn = document.getElementById('btn-search-loc');
    btn.textContent = "...";
    fetch(`https://nominatim.openstreetmap.org/search?format=json&limit=5&q=${encodeURIComponent(query)}`)
        .then(res => res.json())
        .then(data => {
            btn.textContent = "Search";
            if (data && data.length > 0) {
                var bestResult = data.find(d => d.class === 'place') || data[0];
                var lat = parseFloat(bestResult.lat);
                var lon = parseFloat(bestResult.lon);
                var name = bestResult.display_name.split(',')[0];
                map.flyTo([lat, lon], 14);
                if (marker) map.removeLayer(marker);
                marker = L.marker([lat, lon]).addTo(map);
                document.getElementById('latitude').value = lat;
                document.getElementById('longitude').value = lon;
                document.getElementById('location').value = name;
            } else {
                showCustomAlert("Not Found", "Location not found. Try a different search term.");
            }
        })
        .catch(err => {
            btn.textContent = "Search";
            showCustomAlert("Error", "Network error occurred while searching location.");
        });
}

// Ensure Location is pinned before selecting media
function verifyLocationPinned() {
    if (!document.getElementById('latitude').value) {
        showCustomAlert("Location Required", "Please pin the exact location on the map (Step 1) before uploading or recording media.");
        return false;
    }
    return true;
}

// -------------------------------------------------------------
// Drag & Drop / File Upload (Photos and Videos)
// -------------------------------------------------------------
dropZone.addEventListener('dragover', e => { e.preventDefault(); dropZone.classList.add('drag-over'); });
dropZone.addEventListener('dragleave', () => dropZone.classList.remove('drag-over'));
dropZone.addEventListener('drop', e => {
    e.preventDefault();
    dropZone.classList.remove('drag-over');
    if (!verifyLocationPinned()) return;
    handleIncomingFiles(e.dataTransfer.files);
});

mediaFileInput.addEventListener('click', e => {
    if (!verifyLocationPinned()) e.preventDefault();
});

mediaFileInput.addEventListener('change', () => {
    handleIncomingFiles(mediaFileInput.files);
});

function handleIncomingFiles(fileList) {
    if (!fileList || fileList.length === 0) return;
    
    // Check if any file is a video
    const videoFile = Array.from(fileList).find(f => f.type.startsWith('video/') || f.name.match(/\.(mp4|mov|avi|webm|mkv)$/i));
    
    if (videoFile) {
        // Handle Video Mode
        setVideoMedia(videoFile);
    } else {
        // Handle Photo Mode (single or multiple)
        const imageFiles = Array.from(fileList).filter(f => f.type.startsWith('image/'));
        if (imageFiles.length > 0) {
            imageFiles.forEach(f => {
                capturedPhotos.push({
                    file: f,
                    url: URL.createObjectURL(f)
                });
            });
            renderPhotoGallery();
        }
    }
}

// -------------------------------------------------------------
// Camera / Record Flow
// -------------------------------------------------------------
document.getElementById('btn-open-camera-modal').addEventListener('click', function() {
    // Acquire geolocation automatically when opening camera
    if (navigator.geolocation) {
        navigator.geolocation.getCurrentPosition(function(pos) {
            const lat = pos.coords.latitude;
            const lng = pos.coords.longitude;
            map.flyTo([lat, lng], 16);
            if (marker) map.removeLayer(marker);
            marker = L.marker([lat, lng]).addTo(map);
            document.getElementById('latitude').value = lat;
            document.getElementById('longitude').value = lng;
            document.getElementById('location').value = "Live Camera Location";
        }, function(err) {
            console.warn("Geolocation permission denied, user can pin on map.");
        });
    }
    choiceModal.classList.add('active');
});

// User Chooses: Take Photo
document.getElementById('btn-select-photo-mode').addEventListener('click', function() {
    choiceModal.classList.remove('active');
    startCameraViewfinder('photo');
});

// User Chooses: Record Video
document.getElementById('btn-select-video-mode').addEventListener('click', function() {
    choiceModal.classList.remove('active');
    startCameraViewfinder('video');
});

let vfLidarOn = true;
let vfRoadOnly = true;
let vfRoadOk = true;
let vfSendingFrame = false;
let vfLatestOverlayImg = null;
let vfAnimId = null;
let vfStreamTimer = null;
const vfLidarCanvas = document.getElementById('viewfinder-lidar-canvas');
const btnVfToggleRoadOnly = document.getElementById('btn-vf-toggle-roadonly');
if (btnVfToggleRoadOnly) {
    btnVfToggleRoadOnly.addEventListener('click', function() {
        vfRoadOnly = !vfRoadOnly;
        this.textContent = vfRoadOnly ? '🛣️ Road-Only: ON' : 'Road-Only: OFF';
        this.style.background = vfRoadOnly ? '#10b981' : 'rgba(255,255,255,0.14)';
        this.style.color = vfRoadOnly ? '#000' : '#fff';
    });
}
const btnVfToggleLidar = document.getElementById('btn-vf-toggle-lidar');
if (btnVfToggleLidar) {
    btnVfToggleLidar.addEventListener('click', function() {
        vfLidarOn = !vfLidarOn;
        this.textContent = vfLidarOn ? '⚡ LiDAR 3D: ON' : 'LiDAR 3D: OFF';
        this.style.background = vfLidarOn ? '#FFD500' : 'rgba(255,255,255,0.14)';
        this.style.color = vfLidarOn ? '#000' : '#fff';
        if (!vfLidarOn) vfLatestOverlayImg = null;
    });
}

function drawViewfinderLidarLoop() {
    if (!viewfinderModal.classList.contains('active')) return;
    if (liveStreamPlayer.readyState >= 2 && liveStreamPlayer.videoWidth > 0 && vfLidarCanvas) {
        if (vfLidarCanvas.width !== liveStreamPlayer.videoWidth || vfLidarCanvas.height !== liveStreamPlayer.videoHeight) {
            vfLidarCanvas.width = liveStreamPlayer.videoWidth;
            vfLidarCanvas.height = liveStreamPlayer.videoHeight;
        }
        const cx = vfLidarCanvas.getContext('2d');
        if (vfLidarOn && vfLatestOverlayImg && vfLatestOverlayImg.complete) {
            cx.drawImage(vfLatestOverlayImg, 0, 0, vfLidarCanvas.width, vfLidarCanvas.height);
        } else {
            cx.drawImage(liveStreamPlayer, 0, 0, vfLidarCanvas.width, vfLidarCanvas.height);
        }
    }
    vfAnimId = requestAnimationFrame(drawViewfinderLidarLoop);
}

async function pumpViewfinderLidarFrame() {
    if (!viewfinderModal.classList.contains('active')) return;
    if (vfLidarOn && !vfSendingFrame && liveStreamPlayer.readyState >= 2 && liveStreamPlayer.videoWidth > 0) {
        vfSendingFrame = true;
        try {
            const tw = 480;
            const th = Math.max(180, Math.round(liveStreamPlayer.videoHeight * (tw / liveStreamPlayer.videoWidth)));
            snapshotCanvas.width = tw;
            snapshotCanvas.height = th;
            snapshotCanvas.getContext('2d').drawImage(liveStreamPlayer, 0, 0, tw, th);
            const blob = await new Promise(res => snapshotCanvas.toBlob(res, 'image/jpeg', 0.78));
            if (blob) {
                const fd = new FormData();
                fd.append('file', blob, 'vf_lidar_frame.jpg');
                const resp = await fetch(`http://127.0.0.1:8001/lidar-stream-frame?road_only_view=${vfRoadOnly ? 'true' : 'false'}`, { method: 'POST', body: fd });
                if (resp.ok) {
                    const data = await resp.json();
                    if (data.overlay_frame) {
                        const im = new Image();
                        im.onload = () => { vfLatestOverlayImg = im; };
                        im.src = data.overlay_frame;
                    }
                    if (data.heatmap_mini) {
                        document.getElementById('vf-hm-img').src = data.heatmap_mini;
                        document.getElementById('vf-hm-box').style.display = 'block';
                    }
                    vfRoadOk = data.is_road !== false;
                    const gateEl = document.getElementById('vf-gate-status');
                    if (gateEl) {
                        if (!vfRoadOk) {
                            gateEl.textContent = data.photobomb_blocked ? 'PHOTOBOMB!' : 'NOT A ROAD';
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
                    const pciEl = document.getElementById('vf-pci');
                    pciEl.textContent = vfRoadOk ? `${pci}/100` : 'REJECTED';
                    pciEl.style.color = !vfRoadOk ? '#ef4444' : (pci < 55 ? '#ef4444' : (pci < 75 ? '#f59e0b' : '#10b981'));
                    const gf = data.geometric_features || {};
                    document.getElementById('vf-depth').textContent = `${Number(gf.max_depression_depth_m ?? 0).toFixed(2)} m`;
                    document.getElementById('vf-cracks').textContent = `${Number(gf.crack_length_cm ?? 0).toFixed(1)} cm`;
                    document.getElementById('vf-potholes').textContent = `${gf.pothole_count ?? 0}`;
                }
            }
        } catch (err) {
            console.warn('Viewfinder LiDAR error:', err);
        } finally {
            vfSendingFrame = false;
        }
    }
    vfStreamTimer = setTimeout(pumpViewfinderLidarFrame, 280);
}

async function startCameraViewfinder(mode) {
    currentMediaMode = mode;
    try {
        // Request camera stream (environment / rear camera preference on smartphones)
        mediaStream = await navigator.mediaDevices.getUserMedia({
            video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } },
            audio: false
        });
        liveStreamPlayer.srcObject = mediaStream;
        await liveStreamPlayer.play();
        viewfinderModal.classList.add('active');
        vfLidarOn = true;
        if (btnVfToggleLidar) {
            btnVfToggleLidar.textContent = '⚡ LiDAR 3D: ON';
            btnVfToggleLidar.style.background = '#FFD500';
            btnVfToggleLidar.style.color = '#000';
        }
        drawViewfinderLidarLoop();
        pumpViewfinderLidarFrame();

        if (mode === 'photo') {
            btnSnapPhoto.style.display = 'flex';
            btnToggleRecord.style.display = 'none';
            recIndicator.classList.remove('active');
            viewfinderModeLabel.textContent = "📸 Photo + LiDAR 3D — Align Road";
        } else {
            btnSnapPhoto.style.display = 'none';
            btnToggleRecord.style.display = 'flex';
            btnToggleRecord.innerHTML = '🔴 Start Recording';
            btnToggleRecord.style.background = '#ef4444';
            recIndicator.classList.remove('active');
            viewfinderModeLabel.textContent = "🎥 Video + LiDAR 3D — Click to Record";
        }
    } catch (err) {
        console.error("Camera access error:", err);
        // Fallback to native mobile file input capture if getUserMedia is blocked
        if (mode === 'photo') {
            triggerNativeCapture('image/*');
        } else {
            triggerNativeCapture('video/*');
        }
    }
}

function triggerNativeCapture(acceptType) {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = acceptType;
    input.capture = 'environment';
    input.onchange = function() {
        if (input.files && input.files.length > 0) {
            handleIncomingFiles(input.files);
        }
    };
    input.click();
}

function stopCameraStream() {
    if (vfStreamTimer) { clearTimeout(vfStreamTimer); vfStreamTimer = null; }
    if (vfAnimId) { cancelAnimationFrame(vfAnimId); vfAnimId = null; }
    vfLatestOverlayImg = null;
    vfSendingFrame = false;
    if (mediaStream) {
        mediaStream.getTracks().forEach(track => track.stop());
        mediaStream = null;
    }
    liveStreamPlayer.srcObject = null;
    viewfinderModal.classList.remove('active');
    if (recordInterval) clearInterval(recordInterval);
}

btnCloseViewfinder.addEventListener('click', stopCameraStream);

// -------------------------------------------------------------
// Photo Capture Logic
// -------------------------------------------------------------
btnSnapPhoto.addEventListener('click', function() {
    if (!liveStreamPlayer.videoWidth) return;
    
    snapshotCanvas.width = liveStreamPlayer.videoWidth;
    snapshotCanvas.height = liveStreamPlayer.videoHeight;
    const ctx = snapshotCanvas.getContext('2d');
    ctx.drawImage(liveStreamPlayer, 0, 0, snapshotCanvas.width, snapshotCanvas.height);
    
    snapshotCanvas.toBlob(function(blob) {
        const photoFile = new File([blob], `road_photo_${Date.now()}.jpg`, { type: 'image/jpeg' });
        capturedPhotos.push({
            file: photoFile,
            url: URL.createObjectURL(blob)
        });
        
        stopCameraStream();
        renderPhotoGallery();
    }, 'image/jpeg', 0.92);
});

function renderPhotoGallery() {
    capturedVideo = null;
    videoPreviewWrap.style.display = 'none';
    photoPreviewWrap.style.display = 'block';
    previewBox.style.display = 'flex';
    document.getElementById('upload-actions-wrap').style.display = 'none';
    
    previewTypeBadge.textContent = `📸 ${capturedPhotos.length} Photo${capturedPhotos.length > 1 ? 's' : ''} Captured`;
    previewMetaInfo.textContent = "AI will analyze the primary view. Click + to add more angles.";

    photoGrid.innerHTML = '';
    capturedPhotos.forEach((item, index) => {
        const card = document.createElement('div');
        card.className = 'photo-thumb-card';
        card.innerHTML = `
            <img src="${item.url}" alt="Road photo ${index+1}">
            ${index === 0 ? '<span style="position:absolute; bottom:3px; left:3px; background:#FFD500; color:black; font-size:9px; font-weight:800; padding:1px 5px; border-radius:3px;">PRIMARY</span>' : ''}
            <button type="button" class="btn-remove-thumb" onclick="removePhoto(${index})">✕</button>
        `;
        photoGrid.appendChild(card);
    });

    // Option to click another image
    const addMoreBtn = document.createElement('div');
    addMoreBtn.className = 'btn-add-more-photos';
    addMoreBtn.innerHTML = `
        <svg fill="none" stroke="currentColor" viewBox="0 0 24 24" style="width:22px;height:22px;"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v16m8-8H4"></path></svg>
        <span>Add Another Photo</span>
    `;
    addMoreBtn.onclick = function() {
        startCameraViewfinder('photo');
    };
    photoGrid.appendChild(addMoreBtn);

    btnAnalyze.disabled = capturedPhotos.length === 0;
}

window.removePhoto = function(index) {
    capturedPhotos.splice(index, 1);
    if (capturedPhotos.length === 0) {
        resetMedia();
    } else {
        renderPhotoGallery();
    }
};

// -------------------------------------------------------------
// Video Recording Logic (One-Click Start, One-Click Stop)
// -------------------------------------------------------------
let isRecording = false;

btnToggleRecord.addEventListener('click', function() {
    if (!isRecording) {
        // Start recording
        recordedChunks = [];
        let options = { mimeType: 'video/webm;codecs=vp9' };
        if (!MediaRecorder.isTypeSupported(options.mimeType)) {
            options = { mimeType: 'video/webm' };
            if (!MediaRecorder.isTypeSupported(options.mimeType)) {
                options = { mimeType: 'video/mp4' };
            }
        }

        try {
            mediaRecorder = new MediaRecorder(mediaStream, options);
        } catch (e) {
            mediaRecorder = new MediaRecorder(mediaStream);
        }

        mediaRecorder.ondataavailable = function(e) {
            if (e.data.size > 0) recordedChunks.push(e.data);
        };

        mediaRecorder.onstop = function() {
            const blob = new Blob(recordedChunks, { type: mediaRecorder.mimeType || 'video/webm' });
            const videoFile = new File([blob], `road_survey_${Date.now()}.webm`, { type: blob.type });
            setVideoMedia(videoFile);
            stopCameraStream();
        };

        mediaRecorder.start(1000);
        isRecording = true;
        btnToggleRecord.innerHTML = '⏹️ Stop Recording';
        btnToggleRecord.style.background = '#f59e0b';
        recIndicator.classList.add('active');
        recordSeconds = 0;
        recTimer.textContent = "00:00";
        recordInterval = setInterval(() => {
            recordSeconds++;
            const mins = String(Math.floor(recordSeconds / 60)).padStart(2, '0');
            const secs = String(recordSeconds % 60).padStart(2, '0');
            recTimer.textContent = `${mins}:${secs}`;
        }, 1000);
    } else {
        // Stop recording
        mediaRecorder.stop();
        isRecording = false;
        clearInterval(recordInterval);
        recIndicator.classList.remove('active');
        btnToggleRecord.innerHTML = '🔴 Start Recording';
        btnToggleRecord.style.background = '#ef4444';
    }
});

function setVideoMedia(file) {
    capturedPhotos = [];
    capturedVideo = {
        file: file,
        url: URL.createObjectURL(file)
    };

    photoPreviewWrap.style.display = 'none';
    videoPreviewWrap.style.display = 'block';
    videoPreviewPlayer.src = capturedVideo.url;
    previewBox.style.display = 'flex';
    document.getElementById('upload-actions-wrap').style.display = 'none';

    previewTypeBadge.textContent = '🎥 Video Survey Recorded';
    const mb = (file.size / (1024 * 1024)).toFixed(1);
    previewMetaInfo.textContent = `${file.name || 'Road Video'} (${mb} MB) — Ready for AI analysis`;

    btnAnalyze.disabled = false;
}

// Reset / Clear Media
function resetMedia() {
    capturedPhotos = [];
    capturedVideo = null;
    mediaFileInput.value = '';
    previewBox.style.display = 'none';
    videoPreviewPlayer.pause();
    videoPreviewPlayer.src = '';
    document.getElementById('upload-actions-wrap').style.display = 'grid';
    btnAnalyze.disabled = true;
}

btnClearMedia.addEventListener('click', resetMedia);

// -------------------------------------------------------------
// Form Submission with FormData
// -------------------------------------------------------------
uploadForm.addEventListener('submit', function(e) {
    e.preventDefault();
    if (!verifyLocationPinned()) return;
    
    if (capturedPhotos.length === 0 && !capturedVideo) {
        showCustomAlert("No Media", "Please capture or upload at least one photo or video.");
        return;
    }

    const formData = new FormData(uploadForm);

    if (capturedVideo) {
        formData.append('road_video', capturedVideo.file);
        formData.append('road_image', capturedVideo.file);
    } else if (capturedPhotos.length > 0) {
        formData.append('road_image', capturedPhotos[0].file);
        capturedPhotos.forEach(p => {
            formData.append('road_images[]', p.file);
        });
    }

    document.getElementById('loading-overlay').classList.add('active');

    fetch(uploadForm.action, {
        method: 'POST',
        body: formData,
        headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'text/html,application/json'
        }
    })
    .then(async response => {
        if (!response.ok) {
            const text = await response.text();
            throw new Error(text || "Server error occurred during analysis.");
        }
        // Redirect or load the returned response URL
        window.location.href = response.url;
    })
    .catch(err => {
        document.getElementById('loading-overlay').classList.remove('active');
        console.error("Analysis submission error:", err);
        showCustomAlert("Analysis Failed", "Could not complete AI road analysis. Please make sure the Python AI engine is running.");
    });
});
</script>
@endsection
