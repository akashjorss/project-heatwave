/**
 * Project Heatwave — Three.js Live 3D Nuclear Power Plant Digital Twin (Background)
 *
 * Dynamically renders the active French CNPE:
 *  - golfech       : 2x P'4 PWR domes + 2 hyperbolic cooling towers + Garonne river
 *  - saint_laurent : 2x CP2 PWR domes + 2 hyperbolic cooling towers + Loire sandbanks
 *  - tricastin     : 4x CP1 PWR domes + open-circuit Canal de Donzère-Mondragon (no towers)
 *
 * Physically reacts to real-time telemetry:
 *  - Steam plume volume & lift scale with reactor thermal output
 *  - River flow velocity & water stage react to upstream flow Q (m3/s)
 *  - Downstream thermal dispersion plume shifts cyan -> amber -> crimson near ASN 28°C
 *  - Sun azimuth, heatwave haze, night floodlights & aviation beacons follow replay clock
 */

(function () {
  "use strict";

  const CAMERA_PRESETS = {
    overview: { theta: 0.68, phi: 1.06, radius: 74, target: [0, 5.5, 2] },
    towers:   { theta: 1.22, phi: 1.24, radius: 50, target: [-4, 11, -6] },
    outfall:  { theta: 0.32, phi: 1.04, radius: 46, target: [16, 2.2, 13] },
    river:    { theta: -0.22, phi: 1.15, radius: 66, target: [8, 3.0, 14] },
  };

  function lerp(a, b, t) {
    return a + (b - a) * t;
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function createRadialGlowTexture(innerRgba, midRgba, outerRgba, size = 128) {
    const c = document.createElement("canvas");
    c.width = size;
    c.height = size;
    const ctx = c.getContext("2d");
    const g = ctx.createRadialGradient(size / 2, size / 2, 2, size / 2, size / 2, size / 2);
    g.addColorStop(0, innerRgba);
    g.addColorStop(0.45, midRgba);
    g.addColorStop(1, outerRgba);
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, size, size);
    const tex = new THREE.CanvasTexture(c);
    tex.needsUpdate = true;
    return tex;
  }

  function createWaterTexture() {
    const c = document.createElement("canvas");
    c.width = 512;
    c.height = 512;
    const ctx = c.getContext("2d");
    ctx.fillStyle = "#0e3c59";
    ctx.fillRect(0, 0, 512, 512);
    for (let i = 0; i < 420; i++) {
      const x = Math.random() * 512;
      const y = Math.random() * 512;
      const w = 18 + Math.random() * 64;
      const h = 1.5 + Math.random() * 2.5;
      ctx.fillStyle = `rgba(148, 226, 255, ${0.05 + Math.random() * 0.14})`;
      ctx.fillRect(x, y, w, h);
    }
    const tex = new THREE.CanvasTexture(c);
    tex.wrapS = THREE.RepeatWrapping;
    tex.wrapT = THREE.RepeatWrapping;
    tex.repeat.set(8, 2.5);
    return tex;
  }

  function createPlumeTexture() {
    const c = document.createElement("canvas");
    c.width = 512;
    c.height = 128;
    const ctx = c.getContext("2d");
    const grad = ctx.createLinearGradient(0, 64, 512, 64);
    grad.addColorStop(0.0, "rgba(255,255,255,0.0)");
    grad.addColorStop(0.08, "rgba(255,255,255,0.92)");
    grad.addColorStop(0.48, "rgba(255,255,255,0.58)");
    grad.addColorStop(0.85, "rgba(255,255,255,0.16)");
    grad.addColorStop(1.0, "rgba(255,255,255,0.0)");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, 512, 128);

    // Taper top & bottom edges softly
    ctx.globalCompositeOperation = "destination-in";
    const vgrad = ctx.createLinearGradient(0, 0, 0, 128);
    vgrad.addColorStop(0.0, "rgba(255,255,255,0.0)");
    vgrad.addColorStop(0.25, "rgba(255,255,255,0.85)");
    vgrad.addColorStop(0.5, "rgba(255,255,255,1.0)");
    vgrad.addColorStop(0.75, "rgba(255,255,255,0.85)");
    vgrad.addColorStop(1.0, "rgba(255,255,255,0.0)");
    ctx.fillStyle = vgrad;
    ctx.fillRect(0, 0, 512, 128);

    const tex = new THREE.CanvasTexture(c);
    tex.needsUpdate = true;
    return tex;
  }

  function createHyperbolicTowerGeometry(height, baseR, throatR, topR) {
    const pts = [];
    const steps = 28;
    for (let i = 0; i <= steps; i++) {
      const t = i / steps; // 0 bottom -> 1 top
      const y = t * height;
      // Throat sits around 74% height (classic French EDF aéroréfrigérant silhouette)
      const z = (t - 0.74) / 0.74;
      const r =
        t <= 0.74
          ? throatR + (baseR - throatR) * Math.pow(Math.abs(z), 1.65)
          : throatR + (topR - throatR) * Math.pow((t - 0.74) / 0.26, 1.45);
      pts.push(new THREE.Vector2(r, y));
    }
    return new THREE.LatheGeometry(pts, 40);
  }

  class PlantScene3D {
    constructor(containerEl) {
      this.container = containerEl;
      this.plantKey = "golfech";
      this.layers = { thermal: true, steam: true, beacons: true };
      this.cinematicAutoOrbit = true;
      this.userInteracting = false;

      // Live telemetry state fed from cockpit
      this.telemetry = {
        hourOfDay: 14,
        airTempC: 35.5,
        tUpC: 26.2,
        tDownC: 27.4,
        deltaTC: 1.2,
        maxDownC: 28.0,
        flowM3s: 74,
        vigilanceFlow: 85,
        pElecPct: 95,
        pThermPct: 95,
        powerMw: 2490,
        riskPct: 42,
      };

      // Camera orbit state
      this.camState = { ...CAMERA_PRESETS.overview, target: [...CAMERA_PRESETS.overview.target] };
      this.camTarget = { ...CAMERA_PRESETS.overview, target: [...CAMERA_PRESETS.overview.target] };

      this.anchors = {
        upstream: new THREE.Vector3(-34, 2.5, 16),
        reactors: new THREE.Vector3(-2, 13, -7),
        outfall: new THREE.Vector3(10, 2.5, 12.5),
        downstream: new THREE.Vector3(34, 2.5, 16),
      };

      this.steamParticles = [];
      this.energyPulses = [];
      this.beaconLights = [];
      this.windowMaterials = [];
      this.reactorRings = [];
      this.sandbanks = [];
      this.clock = new THREE.Clock();

      this._initRenderer();
      this._initLightsAndSky();
      this._initTerrainAndRiver();
      this._initPlantGroup();
      this.setPlant("golfech");
      this._bindEvents();
      this._animate();
    }

    _initRenderer() {
      this.scene = new THREE.Scene();
      this.scene.background = new THREE.Color(0x0c1726);
      this.scene.fog = new THREE.FogExp2(0x101c2d, 0.0046);

      const w = this.container.clientWidth || window.innerWidth;
      const h = this.container.clientHeight || window.innerHeight;
      this.camera = new THREE.PerspectiveCamera(42, w / h, 0.5, 520);

      this.renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "high-performance" });
      this.renderer.setSize(w, h);
      this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      this.renderer.shadowMap.enabled = true;
      this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
      this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
      this.renderer.toneMappingExposure = 1.08;
      this.container.appendChild(this.renderer.domElement);
    }

    _initLightsAndSky() {
      this.hemiLight = new THREE.HemisphereLight(0x88bbee, 0x1a2634, 0.85);
      this.scene.add(this.hemiLight);

      this.sunLight = new THREE.DirectionalLight(0xfff1dc, 1.55);
      this.sunLight.position.set(48, 62, 32);
      this.sunLight.castShadow = true;
      this.sunLight.shadow.mapSize.width = 2048;
      this.sunLight.shadow.mapSize.height = 2048;
      this.sunLight.shadow.camera.near = 10;
      this.sunLight.shadow.camera.far = 210;
      const d = 62;
      this.sunLight.shadow.camera.left = -d;
      this.sunLight.shadow.camera.right = d;
      this.sunLight.shadow.camera.top = d;
      this.sunLight.shadow.camera.bottom = -d;
      this.sunLight.shadow.bias = -0.0005;
      this.scene.add(this.sunLight);

      // Subtle cool rim light from river side
      this.rimLight = new THREE.DirectionalLight(0x4cb8ff, 0.35);
      this.rimLight.position.set(-40, 24, 50);
      this.scene.add(this.rimLight);

      // Night floodlights over industrial platform
      this.plantFloodLight = new THREE.PointLight(0xffc987, 0.0, 68, 1.5);
      this.plantFloodLight.position.set(0, 16, -2);
      this.scene.add(this.plantFloodLight);

      // Subtle starry night dome
      const starGeo = new THREE.BufferGeometry();
      const starPos = [];
      for (let i = 0; i < 420; i++) {
        const theta = Math.random() * Math.PI * 2;
        const phi = Math.random() * Math.PI * 0.45;
        const r = 210;
        starPos.push(r * Math.sin(phi) * Math.cos(theta), r * Math.cos(phi) + 12, r * Math.sin(phi) * Math.sin(theta));
      }
      starGeo.setAttribute("position", new THREE.Float32BufferAttribute(starPos, 3));
      this.starMat = new THREE.PointsMaterial({ color: 0xd8ecff, size: 1.15, transparent: true, opacity: 0.0 });
      this.stars = new THREE.Points(starGeo, this.starMat);
      this.scene.add(this.stars);

      // Visible sun disc
      const sunTex = createRadialGlowTexture(
        "rgba(255,250,235,1.0)",
        "rgba(255,190,110,0.45)",
        "rgba(255,120,40,0.0)",
        128
      );
      this.sunSprite = new THREE.Sprite(
        new THREE.SpriteMaterial({ map: sunTex, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false })
      );
      this.sunSprite.scale.set(28, 28, 1);
      this.scene.add(this.sunSprite);
    }

    _initTerrainAndRiver() {
      this.envGroup = new THREE.Group();
      this.scene.add(this.envGroup);

      // Base valley ground with subtle relief
      const groundGeo = new THREE.PlaneGeometry(360, 320, 64, 64);
      groundGeo.rotateX(-Math.PI / 2);
      const pos = groundGeo.attributes.position;
      for (let i = 0; i < pos.count; i++) {
        const x = pos.getX(i);
        const z = pos.getZ(i);
        // Carve river channel around z = 16 (width ~ 20)
        const distRiver = Math.abs(z - 16.5);
        let y = 0;
        if (distRiver < 11.5) {
          y = -2.6 + (distRiver / 11.5) * 1.1;
        } else if (distRiver < 17) {
          const k = (distRiver - 11.5) / 5.5;
          y = lerp(-1.5, 0.35, k * k * (3 - 2 * k));
        } else {
          // Flat nuclear platform on north bank (-22 < z < 4, -36 < x < 36), rolling hills beyond
          const inPad = Math.abs(x) < 38 && z > -28 && z < 4;
          if (inPad) {
            y = 0.45;
          } else {
            const ridge = Math.sin(x * 0.04) * Math.cos(z * 0.045) * 3.8 + Math.sin(x * 0.018 + 1.2) * 4.5;
            const farFactor = clamp((Math.hypot(x * 0.7, z + 5) - 34) / 70, 0, 1);
            y = 0.45 + Math.max(0, ridge + 2.2) * farFactor;
          }
        }
        pos.setY(i, y);
      }
      groundGeo.computeVertexNormals();
      this.groundMat = new THREE.MeshStandardMaterial({
        color: 0x26342a,
        roughness: 0.94,
        metalness: 0.04,
      });
      const ground = new THREE.Mesh(groundGeo, this.groundMat);
      ground.receiveShadow = true;
      this.envGroup.add(ground);

      // Concrete industrial pad
      const padGeo = new THREE.BoxGeometry(64, 0.6, 29);
      const padMat = new THREE.MeshStandardMaterial({ color: 0x3b4452, roughness: 0.88, metalness: 0.08 });
      const pad = new THREE.Mesh(padGeo, padMat);
      pad.position.set(0, 0.28, -9.5);
      pad.receiveShadow = true;
      this.envGroup.add(pad);

      // River embankment retaining wall along plant frontage
      const wallGeo = new THREE.BoxGeometry(74, 2.2, 1.4);
      const wallMat = new THREE.MeshStandardMaterial({ color: 0x5c6776, roughness: 0.82 });
      const wall = new THREE.Mesh(wallGeo, wallMat);
      wall.position.set(0, 0.1, 5.2);
      wall.castShadow = true;
      wall.receiveShadow = true;
      this.envGroup.add(wall);

      // Intake & Outfall concrete channels cutting into the embankment
      const channelMat = new THREE.MeshStandardMaterial({ color: 0x4b5563, roughness: 0.8 });
      [-15, 10].forEach((cx) => {
        const ch = new THREE.Mesh(new THREE.BoxGeometry(5.5, 1.3, 6.2), channelMat);
        ch.position.set(cx, -0.2, 5.8);
        ch.receiveShadow = true;
        this.envGroup.add(ch);
      });

      // Flowing River Water Surface
      this.waterTex = createWaterTexture();
      const riverGeo = new THREE.PlaneGeometry(360, 25, 1, 1);
      riverGeo.rotateX(-Math.PI / 2);
      this.riverMat = new THREE.MeshStandardMaterial({
        map: this.waterTex,
        color: 0x1b6e98,
        roughness: 0.18,
        metalness: 0.55,
        transparent: true,
        opacity: 0.94,
      });
      this.riverMesh = new THREE.Mesh(riverGeo, this.riverMat);
      this.riverMesh.position.set(0, -0.75, 16.5);
      this.riverMesh.receiveShadow = true;
      this.envGroup.add(this.riverMesh);

      // Downstream Thermal Dispersion Plume Mesh (sits slightly above water surface)
      const plumeGeo = new THREE.PlaneGeometry(58, 12.5, 24, 4);
      plumeGeo.rotateX(-Math.PI / 2);
      this.plumeMat = new THREE.MeshBasicMaterial({
        map: createPlumeTexture(),
        color: 0x2dd4bf,
        transparent: true,
        opacity: 0.55,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
      });
      this.plumeMesh = new THREE.Mesh(plumeGeo, this.plumeMat);
      this.plumeMesh.position.set(36, -0.58, 14.5);
      this.envGroup.add(this.plumeMesh);

      // Secondary inner hot core plume right at outfall
      const corePlumeGeo = new THREE.PlaneGeometry(24, 6.4, 12, 2);
      corePlumeGeo.rotateX(-Math.PI / 2);
      this.corePlumeMat = new THREE.MeshBasicMaterial({
        map: createPlumeTexture(),
        color: 0xff922b,
        transparent: true,
        opacity: 0.42,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
      });
      this.corePlumeMesh = new THREE.Mesh(corePlumeGeo, this.corePlumeMat);
      this.corePlumeMesh.position.set(20, -0.54, 12.2);
      this.envGroup.add(this.corePlumeMesh);

      // Sensor Buoys (Upstream & Downstream)
      this._addRiverBuoy(-34, 16.5, 0x38bdf8);
      this._addRiverBuoy(34, 16.5, 0xff7000);

      // Stylized Mediterranean/French river valley trees on far bank
      this._populateTrees();
    }

    _addRiverBuoy(x, z, colorHex) {
      const g = new THREE.Group();
      const base = new THREE.Mesh(
        new THREE.CylinderGeometry(0.65, 0.85, 0.8, 12),
        new THREE.MeshStandardMaterial({ color: 0xe2e8f0, roughness: 0.4 })
      );
      const beacon = new THREE.Mesh(
        new THREE.SphereGeometry(0.32, 10, 10),
        new THREE.MeshBasicMaterial({ color: colorHex })
      );
      beacon.position.y = 0.72;
      g.add(base, beacon);
      g.position.set(x, -0.55, z);
      this.envGroup.add(g);
    }

    _populateTrees() {
      const trunkMat = new THREE.MeshStandardMaterial({ color: 0x3b2d22, roughness: 0.95 });
      const foliageMat = new THREE.MeshStandardMaterial({ color: 0x223b2a, roughness: 0.9 });
      const spots = [
        [-45, 33], [-32, 35], [-18, 32], [-4, 36], [12, 34], [27, 35], [44, 33],
        [-48, -16], [-44, -24], [43, -18], [48, -10], [38, -26], [-36, -29], [20, -32], [-15, -31],
      ];
      spots.forEach(([x, z], idx) => {
        const s = 0.85 + (idx % 4) * 0.25;
        const g = new THREE.Group();
        const trunk = new THREE.Mesh(new THREE.CylinderGeometry(0.25 * s, 0.38 * s, 2.2 * s, 6), trunkMat);
        trunk.position.y = 1.1 * s;
        const crown = new THREE.Mesh(new THREE.DodecahedronGeometry(1.85 * s, 0), foliageMat);
        crown.position.y = 3.0 * s;
        crown.castShadow = true;
        g.add(trunk, crown);
        g.position.set(x, 0.5, z);
        this.envGroup.add(g);
      });
    }

    _initPlantGroup() {
      this.plantGroup = new THREE.Group();
      this.scene.add(this.plantGroup);

      // Shared Steam Sprite Texture
      this.steamTex = createRadialGlowTexture(
        "rgba(245,250,255,0.68)",
        "rgba(220,235,250,0.30)",
        "rgba(200,220,245,0.0)",
        128
      );
      this.steamGroup = new THREE.Group();
      this.scene.add(this.steamGroup);
    }

    setPlant(plantKey) {
      this.plantKey = plantKey;
      // Clear previous meshes cleanly
      while (this.plantGroup.children.length) {
        this.plantGroup.remove(this.plantGroup.children[0]);
      }
      while (this.steamGroup.children.length) {
        this.steamGroup.remove(this.steamGroup.children[0]);
      }
      this.steamParticles = [];
      this.energyPulses = [];
      this.beaconLights = [];
      this.windowMaterials = [];
      this.reactorRings = [];
      this.sandbanks = [];

      const concreteMat = new THREE.MeshStandardMaterial({ color: 0x9aa6b5, roughness: 0.78, metalness: 0.06 });
      const darkConcreteMat = new THREE.MeshStandardMaterial({ color: 0x5c6878, roughness: 0.85, metalness: 0.1 });
      const roofMat = new THREE.MeshStandardMaterial({ color: 0x2b3b4e, roughness: 0.65, metalness: 0.35 });
      const steelMat = new THREE.MeshStandardMaterial({ color: 0x64748b, roughness: 0.42, metalness: 0.65 });
      const winMat = new THREE.MeshStandardMaterial({
        color: 0x7dd3fc,
        emissive: 0x38bdf8,
        emissiveIntensity: 0.25,
        roughness: 0.2,
      });
      this.windowMaterials.push(winMat);

      const isOpenCircuit = plantKey === "tricastin";
      const numUnits = plantKey === "tricastin" ? 4 : 2;
      const towerOrigins = [];

      // 1. Reactor Containment Buildings (PWR Domes)
      const domeRadius = numUnits === 4 ? 3.9 : 4.6;
      const domeHeight = numUnits === 4 ? 10.5 : 12.0;
      const spacing = numUnits === 4 ? 11.2 : 13.8;
      const startX = -((numUnits - 1) * spacing) / 2 + (isOpenCircuit ? 0 : 7.5);

      for (let u = 0; u < numUnits; u++) {
        const ux = startX + u * spacing;
        const uz = -4.5;
        const unitGroup = new THREE.Group();

        const cyl = new THREE.Mesh(
          new THREE.CylinderGeometry(domeRadius, domeRadius + 0.15, domeHeight, 28),
          concreteMat
        );
        cyl.position.y = domeHeight / 2;
        cyl.castShadow = true;
        cyl.receiveShadow = true;
        unitGroup.add(cyl);

        const dome = new THREE.Mesh(
          new THREE.SphereGeometry(domeRadius, 28, 16, 0, Math.PI * 2, 0, Math.PI / 2),
          concreteMat
        );
        dome.position.y = domeHeight;
        dome.castShadow = true;
        unitGroup.add(dome);

        // Polar crane collar + subtle glowing status telemetry ring
        const collar = new THREE.Mesh(
          new THREE.TorusGeometry(domeRadius + 0.12, 0.22, 10, 32),
          darkConcreteMat
        );
        collar.rotation.x = Math.PI / 2;
        collar.position.y = domeHeight - 0.5;
        unitGroup.add(collar);

        const ringMat = new THREE.MeshBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.85 });
        const statusRing = new THREE.Mesh(
          new THREE.TorusGeometry(domeRadius + 0.24, 0.11, 8, 36),
          ringMat
        );
        statusRing.rotation.x = Math.PI / 2;
        statusRing.position.y = domeHeight - 1.2;
        unitGroup.add(statusRing);
        this.reactorRings.push(ringMat);

        // Auxiliary nuclear building adjacent
        const aux = new THREE.Mesh(new THREE.BoxGeometry(domeRadius * 1.4, 7.2, 5.8), darkConcreteMat);
        aux.position.set(0, 3.6, -domeRadius - 2.2);
        aux.castShadow = true;
        aux.receiveShadow = true;
        unitGroup.add(aux);

        unitGroup.position.set(ux, 0.55, uz);
        this.plantGroup.add(unitGroup);

        if (isOpenCircuit) {
          // Open-circuit minor condenser vent steam
          towerOrigins.push({ x: ux, y: domeHeight + 2.2, z: uz + 3.2, radius: 1.1, scale: 0.42 });
        }
      }

      // 2. Turbine Hall (Salle des Machines) facing the river
      const hallW = numUnits === 4 ? 45 : 29;
      const hall = new THREE.Mesh(new THREE.BoxGeometry(hallW, 7.2, 7.4), roofMat);
      hall.position.set(isOpenCircuit ? 0 : 7.5, 4.15, 1.5);
      hall.castShadow = true;
      hall.receiveShadow = true;
      this.plantGroup.add(hall);

      // Glowing turbine hall window strip
      const winStrip = new THREE.Mesh(new THREE.BoxGeometry(hallW - 2.0, 1.25, 7.55), winMat);
      winStrip.position.set(isOpenCircuit ? 0 : 7.5, 5.2, 1.5);
      this.plantGroup.add(winStrip);

      // 3. Hyperbolic Cooling Towers (Golfech & Saint-Laurent ONLY — closed circuit!)
      if (!isOpenCircuit) {
        const towerCoords = [
          { x: -16.5, z: -13.2 },
          { x: -3.2, z: -15.8 },
        ];
        const towerH = plantKey === "golfech" ? 26.5 : 22.5;
        const towerGeo = createHyperbolicTowerGeometry(towerH, 6.2, 3.65, 4.15);
        const towerMat = new THREE.MeshStandardMaterial({
          color: 0xb7c2ce,
          roughness: 0.84,
          metalness: 0.04,
          side: THREE.DoubleSide,
        });

        towerCoords.forEach((tc) => {
          const tg = new THREE.Group();
          const shell = new THREE.Mesh(towerGeo, towerMat);
          shell.position.y = 2.0;
          shell.castShadow = true;
          shell.receiveShadow = true;
          tg.add(shell);

          // Cold-water basin & diagonal X-struts at tower base
          const basin = new THREE.Mesh(
            new THREE.CylinderGeometry(6.5, 6.7, 1.4, 32),
            darkConcreteMat
          );
          basin.position.y = 0.7;
          tg.add(basin);

          const basinWater = new THREE.Mesh(
            new THREE.CylinderGeometry(6.1, 6.1, 0.25, 28),
            new THREE.MeshBasicMaterial({ color: 0x0ea5e9, transparent: true, opacity: 0.65 })
          );
          basinWater.position.y = 1.35;
          tg.add(basinWater);

          for (let s = 0; s < 16; s++) {
            const ang = (s / 16) * Math.PI * 2;
            const strut = new THREE.Mesh(new THREE.CylinderGeometry(0.14, 0.14, 2.5, 6), concreteMat);
            strut.position.set(Math.cos(ang) * 6.05, 1.75, Math.sin(ang) * 6.05);
            strut.rotation.z = Math.cos(ang) * 0.26;
            strut.rotation.x = Math.sin(ang) * 0.26;
            tg.add(strut);
          }

          // Red/white aviation warning lights at top rim
          for (let b = 0; b < 4; b++) {
            const ang = (b / 4) * Math.PI * 2;
            const bMat = new THREE.MeshBasicMaterial({ color: 0xff2a2a });
            const bulb = new THREE.Mesh(new THREE.SphereGeometry(0.26, 8, 8), bMat);
            bulb.position.set(Math.cos(ang) * 4.2, towerH + 2.15, Math.sin(ang) * 4.2);
            tg.add(bulb);
            this.beaconLights.push(bMat);
          }

          tg.position.set(tc.x, 0.55, tc.z);
          this.plantGroup.add(tg);
          towerOrigins.push({ x: tc.x, y: towerH + 2.4, z: tc.z, radius: 3.1, scale: 1.0 });
        });
      }

      // 4. Plant-specific river features (Loire sandbanks for Saint-Laurent; Concrete canal walls for Tricastin)
      if (plantKey === "saint_laurent") {
        const sandMat = new THREE.MeshStandardMaterial({ color: 0xc2b280, roughness: 0.96 });
        [[-22, 22, 13, 4], [24, 23, 16, 4.5], [-4, 24.5, 11, 3.2]].forEach(([sx, sz, sw, sd]) => {
          const bank = new THREE.Mesh(new THREE.BoxGeometry(sw, 0.7, sd), sandMat);
          bank.position.set(sx, -1.05, sz);
          bank.rotation.y = 0.08;
          this.plantGroup.add(bank);
          this.sandbanks.push(bank);
        });
      } else if (plantKey === "tricastin") {
        // Engineered concrete opposite bank for Canal de Donzère-Mondragon
        const canalWall = new THREE.Mesh(new THREE.BoxGeometry(160, 2.0, 1.4), darkConcreteMat);
        canalWall.position.set(0, -0.1, 26.8);
        this.plantGroup.add(canalWall);
      }

      // 5. 400kV RTE Switchyard & Animated Power Lines
      this._buildSwitchyard(steelMat);

      // 6. Initialize Steam Particle Pool
      this._initSteamPool(towerOrigins);

      // Update 3D telemetry anchor positions
      this.anchors.reactors.set(isOpenCircuit ? 0 : 7.5, domeHeight + 2.5, -4.5);
    }

    _buildSwitchyard(steelMat) {
      const pylonXs = [23, 35, 48];
      const pylonZ = -14;
      const points = [];

      pylonXs.forEach((px) => {
        const g = new THREE.Group();
        const mast = new THREE.Mesh(new THREE.CylinderGeometry(0.18, 0.45, 13, 6), steelMat);
        mast.position.y = 6.5;
        const arm1 = new THREE.Mesh(new THREE.BoxGeometry(4.4, 0.22, 0.22), steelMat);
        arm1.position.y = 11.2;
        const arm2 = new THREE.Mesh(new THREE.BoxGeometry(5.6, 0.22, 0.22), steelMat);
        arm2.position.y = 8.6;
        g.add(mast, arm1, arm2);
        g.position.set(px, 0.55, pylonZ);
        this.plantGroup.add(g);
        points.push(new THREE.Vector3(px, 11.7, pylonZ));
      });

      const lineMat = new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.42 });
      for (let i = 0; i < points.length - 1; i++) {
        const curve = new THREE.QuadraticBezierCurve3(
          points[i],
          new THREE.Vector3((points[i].x + points[i + 1].x) / 2, 9.8, pylonZ),
          points[i + 1]
        );
        const geo = new THREE.BufferGeometry().setFromPoints(curve.getPoints(16));
        this.plantGroup.add(new THREE.Line(geo, lineMat));

        // Animated energy pulse orb gliding toward RTE grid
        const orb = new THREE.Mesh(
          new THREE.SphereGeometry(0.28, 8, 8),
          new THREE.MeshBasicMaterial({ color: 0xff8c2a })
        );
        this.plantGroup.add(orb);
        this.energyPulses.push({ mesh: orb, curve, t: i * 0.45 });
      }
    }

    _initSteamPool(origins) {
      const perOrigin = this.plantKey === "tricastin" ? 14 : 38;
      origins.forEach((orig) => {
        for (let i = 0; i < perOrigin; i++) {
          const mat = new THREE.SpriteMaterial({
            map: this.steamTex,
            transparent: true,
            opacity: 0.0,
            depthWrite: false,
            color: 0xeaf4ff,
          });
          const sprite = new THREE.Sprite(mat);
          const age = Math.random();
          const p = {
            sprite,
            origin: orig,
            age,
            speed: 0.08 + Math.random() * 0.07,
            driftX: (Math.random() - 0.35) * 2.2,
            driftZ: (Math.random() - 0.5) * 1.6,
            seed: Math.random() * Math.PI * 2,
          };
          this.steamParticles.push(p);
          this.steamGroup.add(sprite);
        }
      });
    }

    setCameraPreset(name) {
      const p = CAMERA_PRESETS[name];
      if (!p) return;
      this.camTarget = { theta: p.theta, phi: p.phi, radius: p.radius, target: [...p.target] };
    }

    setLayer(name, enabled) {
      if (name in this.layers) this.layers[name] = Boolean(enabled);
    }

    updateTelemetry(t) {
      Object.assign(this.telemetry, t);
    }

    getProjectedAnchors() {
      const w = this.container.clientWidth || window.innerWidth;
      const h = this.container.clientHeight || window.innerHeight;
      const out = {};
      Object.entries(this.anchors).forEach(([key, vec]) => {
        const v = vec.clone().project(this.camera);
        out[key] = {
          x: (v.x * 0.5 + 0.5) * w,
          y: (-v.y * 0.5 + 0.5) * h,
          visible: v.z < 1 && v.x > -1.05 && v.x < 1.05 && v.y > -1.05 && v.y < 1.05,
        };
      });
      return out;
    }

    _bindEvents() {
      const dom = this.renderer.domElement;
      let dragging = false;
      let lastX = 0;
      let lastY = 0;

      dom.addEventListener("pointerdown", (e) => {
        dragging = true;
        this.userInteracting = true;
        this.cinematicAutoOrbit = false;
        lastX = e.clientX;
        lastY = e.clientY;
      });

      window.addEventListener("pointermove", (e) => {
        if (!dragging) return;
        const dx = e.clientX - lastX;
        const dy = e.clientY - lastY;
        lastX = e.clientX;
        lastY = e.clientY;
        this.camTarget.theta -= dx * 0.0055;
        this.camTarget.phi = clamp(this.camTarget.phi - dy * 0.0045, 0.35, 1.42);
      });

      window.addEventListener("pointerup", () => {
        dragging = false;
        this.userInteracting = false;
      });

      dom.addEventListener(
        "wheel",
        (e) => {
          e.preventDefault();
          this.camTarget.radius = clamp(this.camTarget.radius + e.deltaY * 0.045, 28, 130);
        },
        { passive: false }
      );

      window.addEventListener("resize", () => {
        const w = this.container.clientWidth || window.innerWidth;
        const h = this.container.clientHeight || window.innerHeight;
        this.camera.aspect = w / h;
        this.camera.updateProjectionMatrix();
        this.renderer.setSize(w, h);
      });
    }

    _updateAtmosphereAndVisuals(dt, elapsed) {
      const { hourOfDay, airTempC, tDownC, maxDownC, deltaTC, flowM3s, vigilanceFlow, pElecPct, pThermPct } =
        this.telemetry;

      // 1. Dynamic Sun & Heatwave Sky Lighting (hourOfDay 0..24)
      const sunAngle = ((hourOfDay - 6) / 12) * Math.PI; // 0 at 6h, PI/2 at 12h, PI at 18h
      const daylight = clamp(Math.sin(sunAngle), 0, 1);
      const twilight = clamp(1 - Math.abs(Math.sin(sunAngle)) * 2.4, 0, 1) * (hourOfDay > 4 && hourOfDay < 22 ? 1 : 0);
      const heatFactor = clamp((airTempC - 30) / 11, 0, 1);

      const sunR = 120;
      const sx = Math.cos(sunAngle) * -sunR;
      const sy = Math.max(-18, Math.sin(sunAngle) * sunR * 0.85);
      const sz = -36 + Math.sin(sunAngle) * 28;
      this.sunLight.position.set(sx, Math.max(8, sy), sz);
      this.sunSprite.position.set(sx * 1.4, sy * 1.4, sz * 1.4);
      this.sunSprite.material.opacity = clamp(daylight * 1.2 + twilight * 0.5, 0, 0.9);

      // Sky / fog tinting: deep night slate -> warm dusk -> sunlit heatwave haze
      const nightSky = new THREE.Color(0x070d18);
      const daySky = new THREE.Color(0x1b3352).lerp(new THREE.Color(0x3a2a24), heatFactor * 0.55);
      const duskSky = new THREE.Color(0x33202d);
      const skyColor = nightSky.clone().lerp(daySky, daylight).lerp(duskSky, twilight * 0.45);

      this.scene.background.copy(skyColor);
      this.scene.fog.color.copy(skyColor);
      this.scene.fog.density = 0.0042 + heatFactor * 0.0018 * daylight;

      this.sunLight.intensity = 0.25 + daylight * (1.45 + heatFactor * 0.35);
      this.sunLight.color.setHex(twilight > 0.35 ? 0xff9b54 : heatFactor > 0.5 ? 0xffe2be : 0xfff4e4);
      this.hemiLight.intensity = 0.35 + daylight * 0.65;
      this.plantFloodLight.intensity = (1 - daylight) * 2.4;
      this.starMat.opacity = clamp((1 - daylight) * 0.85, 0, 0.85);

      // Ground aridity shifts slightly during intense heatwave
      this.groundMat.color.setHex(0x213429).lerp(new THREE.Color(0x3c3424), heatFactor * 0.55);

      // Night window illumination
      this.windowMaterials.forEach((m) => {
        m.emissiveIntensity = 0.18 + (1 - daylight) * 0.95;
      });

      // Aviation beacons blink
      const blink = Math.sin(elapsed * 3.8) > 0.15 ? 1 : 0.15;
      this.beaconLights.forEach((m) => {
        m.color.setRGB(blink, 0.12 * blink, 0.1 * blink);
      });

      // Reactor telemetry ring color tracks power & risk
      const powerFrac = clamp(pElecPct / 100, 0, 1);
      const ringColor =
        tDownC >= maxDownC ? 0xef4444 : tDownC >= maxDownC - 0.8 ? 0xf59e0b : 0x38bdf8;
      this.reactorRings.forEach((m) => {
        m.color.setHex(ringColor);
        m.opacity = 0.3 + powerFrac * 0.65;
      });

      // 2. River Flow Velocity & Low-Flow Water Stage
      const flowRatio = clamp(flowM3s / Math.max(1, vigilanceFlow), 0.4, 2.2);
      this.waterTex.offset.x -= dt * (0.14 + flowRatio * 0.26);
      const stageY = -0.95 + clamp(flowRatio - 0.5, 0, 1.0) * 0.35;
      this.riverMesh.position.y = lerp(this.riverMesh.position.y, stageY, 0.08);
      this.plumeMesh.position.y = this.riverMesh.position.y + 0.14;
      this.corePlumeMesh.position.y = this.riverMesh.position.y + 0.18;

      // 3. Thermal Dispersion Plume Color & Intensity
      this.plumeMesh.visible = this.layers.thermal;
      this.corePlumeMesh.visible = this.layers.thermal;
      if (this.layers.thermal) {
        const tempRatio = clamp((tDownC - 24.0) / (maxDownC - 24.0), 0, 1.25);
        let pColor;
        if (tDownC >= maxDownC) {
          pColor = new THREE.Color(0xef4444); // ASN Breach crimson
        } else if (tempRatio > 0.72) {
          pColor = new THREE.Color(0xf59e0b).lerp(new THREE.Color(0xef4444), (tempRatio - 0.72) / 0.28);
        } else {
          pColor = new THREE.Color(0x2dd4bf).lerp(new THREE.Color(0xf59e0b), tempRatio / 0.72);
        }
        const pulse = tDownC >= maxDownC ? 0.14 * Math.sin(elapsed * 4.5) : 0.04 * Math.sin(elapsed * 1.8);
        this.plumeMat.color.copy(pColor);
        this.plumeMat.opacity = clamp(0.28 + clamp(deltaTC / 1.8, 0, 0.55) + pulse, 0.18, 0.88);
        this.corePlumeMat.color.copy(pColor).lerp(new THREE.Color(0xffffff), 0.22);
        this.corePlumeMat.opacity = clamp(0.22 + clamp(deltaTC / 1.6, 0, 0.52) + pulse, 0.14, 0.85);

        const plumeScaleZ = 0.75 + clamp(deltaTC / 2.5, 0, 0.9);
        this.plumeMesh.scale.set(0.85 + powerFrac * 0.35, 1, plumeScaleZ);
      }

      // 4. Steam Plumes scaled by thermal power
      this.steamGroup.visible = this.layers.steam;
      const thermFrac = clamp(pThermPct / 100, 0, 1);
      if (this.layers.steam) {
        for (let i = 0; i < this.steamParticles.length; i++) {
          const p = this.steamParticles[i];
          p.age += dt * p.speed * (0.65 + thermFrac * 0.85);
          if (p.age >= 1.0) p.age -= 1.0;

          const lift = p.age * (10 + thermFrac * 18) * p.origin.scale;
          const windX = Math.pow(p.age, 1.35) * (8.5 + p.driftX);
          const swayZ = Math.sin(elapsed * 0.8 + p.seed + p.age * 4) * 1.1 + p.age * p.driftZ;

          p.sprite.position.set(p.origin.x + windX, p.origin.y + lift, p.origin.z + swayZ);
          const sz = (p.origin.radius * 1.6 + p.age * 11.5 * p.origin.scale) * (0.45 + thermFrac * 0.65);
          p.sprite.scale.set(sz, sz * 0.88, 1);

          const fadeIn = clamp(p.age / 0.15, 0, 1);
          const fadeOut = clamp((1 - p.age) / 0.55, 0, 1);
          p.sprite.material.opacity = fadeIn * fadeOut * (0.08 + thermFrac * 0.42);
        }
      }

      // 5. Switchyard Energy Pulses
      const pulseSpeed = 0.25 + powerFrac * 0.85;
      this.energyPulses.forEach((ep) => {
        ep.t = (ep.t + dt * pulseSpeed) % 1;
        ep.mesh.position.copy(ep.curve.getPoint(ep.t));
        ep.mesh.visible = pElecPct > 5;
      });
    }

    _animate() {
      requestAnimationFrame(() => this._animate());
      const dt = Math.min(0.05, this.clock.getDelta());
      const elapsed = this.clock.elapsedTime;

      if (this.cinematicAutoOrbit && !this.userInteracting) {
        this.camTarget.theta += dt * 0.025;
      }

      // Smooth camera damping
      this.camState.theta = lerp(this.camState.theta, this.camTarget.theta, 0.07);
      this.camState.phi = lerp(this.camState.phi, this.camTarget.phi, 0.07);
      this.camState.radius = lerp(this.camState.radius, this.camTarget.radius, 0.07);
      for (let i = 0; i < 3; i++) {
        this.camState.target[i] = lerp(this.camState.target[i], this.camTarget.target[i], 0.07);
      }

      const { theta, phi, radius, target } = this.camState;
      this.camera.position.set(
        target[0] + radius * Math.sin(phi) * Math.sin(theta),
        target[1] + radius * Math.cos(phi),
        target[2] + radius * Math.sin(phi) * Math.cos(theta)
      );
      this.camera.lookAt(target[0], target[1], target[2]);

      this._updateAtmosphereAndVisuals(dt, elapsed);
      this.renderer.render(this.scene, this.camera);
    }
  }

  window.PlantScene3D = PlantScene3D;
})();
