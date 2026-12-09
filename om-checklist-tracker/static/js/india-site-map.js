/**
 * IndiaSiteMap — 3D Earth Globe & India Operations Site Map (Fixed Fit-to-India Default)
 * Powered by deck.gl _GlobeView.
 */
(function (global) {
  'use strict';

  const INDIA_GEOJSON_URL = '/static/data/india-states.geojson';
  const WORLD_LAND_GEOJSON_URL = '/static/data/world-land.geojson';
  const MAP_SITES_API_URL = '/api/map-sites/';
  const STATE_ZOOM_THRESHOLD = 3.6;
  const SPACE_ZOOM_THRESHOLD = 1.1;

  const INDIA_EXTREMES = [
    [68.1, 23.5], // West (Gujarat)
    [97.4, 28.0], // East (Arunachal Pradesh)
    [77.5, 8.0],  // South (Kanyakumari)
    [76.5, 35.5], // North (Ladakh)
  ];

  const CYBER_DARK_THEME = {
    accent: '#00ffa3',
    onlineColor: [0, 255, 163],
    labelColor: [248, 250, 252, 250],
    labelBg: [8, 13, 24, 225],
  };

  const FALLBACK_GLOBE_VIEW = {
    longitude: 82.0,
    latitude: 21.8,
    zoom: 3.1,
    minZoom: -1.2,
    maxZoom: 18,
  };

  const EARTH_SPHERE_POLYGON = {
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: {
          type: 'Polygon',
          coordinates: [[[-180, -89.9], [180, -89.9], [180, 89.9], [-180, 89.9], [-180, -89.9]]],
        },
      },
    ],
  };

  class IndiaSiteMap {
    constructor(rootEl, config) {
      this.root = rootEl;
      const cfg = config || global.INDIA_SITE_MAP_CONFIG || {};
      this.sites = Array.isArray(cfg.sites) ? cfg.sites : [];

      this.indiaGeoJson = null;
      this.worldLandGeoJson = null;
      this.is3D = true;
      this.animTime = 0;
      this.rafId = null;

      this._cacheElements();
      this.viewState = this._getFitIndiaView();
      this._initDeckGL();
      this._bindControls();
      this._observeResize();
      this._animate();
    }

    _cacheElements() {
      this.canvasEl = this.root.querySelector('[data-ism-canvas]');
      this.solarCanvasEl = this.root.querySelector('[data-ism-solar-canvas]');
      this.btnZoomIn = this.root.querySelector('[data-ism-zoom-in]');
      this.btnZoomOut = this.root.querySelector('[data-ism-zoom-out]');
      this.btnTilt = this.root.querySelector('[data-ism-tilt]');
      this.btnReset = this.root.querySelector('[data-ism-reset]');
      this.modeButtons = Array.from(this.root.querySelectorAll('[data-ism-mode]'));
    }

    _getViewInstance(is3D) {
      if (is3D) {
        const GlobeViewCtor = global.deck._GlobeView || global.deck.GlobeView;
        if (GlobeViewCtor) {
          return new GlobeViewCtor({ id: 'globe', resolution: 10 });
        }
      }
      return new global.deck.MapView({ id: 'map' });
    }

    setDimensionMode(mode) {
      const nextIs3D = mode === '3d';
      if (nextIs3D === this.is3D) return;
      this.is3D = nextIs3D;

      if (this.btnTilt) this.btnTilt.classList.toggle('active', this.is3D);
      this.modeButtons.forEach((btn) => {
        btn.classList.toggle('active', btn.getAttribute('data-ism-mode') === mode);
      });

      const nextViewState = {
        ...this.viewState,
        minZoom: this.is3D ? -1.2 : 2.5,
        maxZoom: 18,
        zoom: this.is3D ? this.viewState.zoom : Math.max(2.5, this.viewState.zoom),
        pitch: 0,
        bearing: 0,
      };
      this.viewState = nextViewState;
      this._syncSpaceClass(this.viewState.zoom);

      if (this.deckgl) {
        this.deckgl.setProps({
          views: this._getViewInstance(this.is3D),
          viewState: this.viewState,
          layers: this._buildLayers(),
        });
      }
    }

    _getFitIndiaView() {
      const rect = this.root.getBoundingClientRect();
      const width = Math.max(300, Math.round(rect.width || this.root.clientWidth || 560));
      const height = Math.max(300, Math.round(rect.height || this.root.clientHeight || 600));
      const pad = 34;
      const centerLon = 82.75;
      const centerLat = 21.8;

      const GlobeViewportCtor = global.deck && (global.deck._GlobeViewport || global.deck.GlobeViewport);
      if (GlobeViewportCtor) {
        try {
          let lo = 0.5;
          let hi = 6.0;
          for (let i = 0; i < 16; i++) {
            const mid = (lo + hi) / 2;
            const vp = new GlobeViewportCtor({
              width,
              height,
              longitude: centerLon,
              latitude: centerLat,
              zoom: mid,
            });
            const fits = INDIA_EXTREMES.every(([lon, lat]) => {
              const [x, y] = vp.project([lon, lat]);
              return x >= pad && x <= width - pad && y >= pad && y <= height - pad;
            });
            if (fits) lo = mid;
            else hi = mid;
          }
          return {
            longitude: centerLon,
            latitude: centerLat,
            zoom: Number(lo.toFixed(2)),
            minZoom: -1.2,
            maxZoom: 18,
          };
        } catch (_e) {
          // Fall back below
        }
      }
      return { ...FALLBACK_GLOBE_VIEW };
    }

    _syncSpaceClass(zoom) {
      this.root.classList.toggle('is-globe', this.is3D && zoom <= SPACE_ZOOM_THRESHOLD);
      const shouldRotate = this.is3D && zoom <= 2.3 && !this._rotationDisabledByReset;
      if (!this._wheelBound && this.canvasEl) {
        this._wheelBound = true;
        this.canvasEl.addEventListener(
          'wheel',
          () => {
            this._rotationDisabledByReset = false;
            this._isWheeling = true;
            clearTimeout(this._wheelTimer);
            this._wheelTimer = setTimeout(() => {
              this._isWheeling = false;
            }, 220);
          },
          { passive: true }
        );
      }
      if (shouldRotate && !this._rotRaf) {
        const tick = () => {
          if (!this.is3D || this.viewState.zoom > 2.3) {
            this._rotRaf = null;
            return;
          }
          if (!this._isDragging && !this._isWheeling && this.deckgl) {
            let nextLon = this.viewState.longitude - 0.06;
            if (nextLon < -180) nextLon += 360;
            this.viewState = { ...this.viewState, longitude: nextLon };
            this.deckgl.setProps({ viewState: this.viewState });
          }
          this._rotRaf = global.requestAnimationFrame(tick);
        };
        this._rotRaf = global.requestAnimationFrame(tick);
      } else if (!shouldRotate && this._rotRaf) {
        global.cancelAnimationFrame(this._rotRaf);
        this._rotRaf = null;
      }
    }

    async _initDeckGL() {
      if (!global.deck || !this.canvasEl) return;

      const [geoJson, worldLand, apiSites] = await Promise.all([
        fetch(INDIA_GEOJSON_URL)
          .then((r) => (r.ok ? r.json() : null))
          .catch(() => null),
        fetch(WORLD_LAND_GEOJSON_URL)
          .then((r) => (r.ok ? r.json() : null))
          .catch(() => null),
        fetch(MAP_SITES_API_URL)
          .then((r) => (r.ok ? r.json() : null))
          .catch(() => null),
      ]);

      this.indiaGeoJson = geoJson;
      this.worldLandGeoJson = worldLand;
      if (apiSites && Array.isArray(apiSites.sites) && apiSites.sites.length > 0) {
        this.sites = apiSites.sites;
      }

      const views = this._getViewInstance(this.is3D);

      this.deckgl = new global.deck.DeckGL({
        container: this.canvasEl,
        views,
        initialViewState: this.viewState,
        controller: true,
        onViewStateChange: ({ viewState: next, interactionState }) => {
          this._isDragging = Boolean(interactionState && interactionState.isDragging);
          this.viewState = next;
          this._syncSpaceClass(next.zoom);
          this.deckgl.setProps({ viewState: this.viewState, layers: this._buildLayers() });
        },
        getTooltip: ({ object }) => {
          if (!object || !object.name) return null;
          const mwhText =
            typeof object.generation_mwh === 'number'
              ? `${object.generation_mwh.toFixed(1)} MWp`
              : object.role || 'Operations Site';
          return {
            html: `
              <div style="padding: 8px 10px; font-family: Inter, sans-serif;">
                <div style="display:flex;align-items:center;gap:6px;margin-bottom:3px;">
                  <span style="width:7px;height:7px;border-radius:50%;background:${CYBER_DARK_THEME.accent};display:inline-block;"></span>
                  <strong style="font-size:13px;">${object.name}</strong>
                </div>
                <div style="font-size:11.5px;opacity:0.9;">${object.state ? object.state + ' • ' : ''}<b>${mwhText}</b></div>
                <div style="font-size:10.5px;opacity:0.65;font-family:JetBrains Mono,monospace;margin-top:3px;">
                  ${object.coordinates[1].toFixed(4)}°N, ${object.coordinates[0].toFixed(4)}°E
                </div>
              </div>
            `,
            style: {
              backgroundColor: 'rgba(8,13,24,0.95)',
              color: '#f8fafc',
              border: `1px solid ${CYBER_DARK_THEME.accent}`,
              borderRadius: '10px',
              boxShadow: '0 10px 28px rgba(0,0,0,0.45)',
            },
          };
        },
        layers: this._buildLayers(),
      });
    }

    _buildLayers() {
      if (!global.deck) return [];
      const tpl = CYBER_DARK_THEME;
      const pulse = this.animTime % 1;
      const zoom = this.viewState.zoom;
      const isSpaceView = this.is3D && zoom <= SPACE_ZOOM_THRESHOLD;
      const showStates = zoom >= STATE_ZOOM_THRESHOLD;
      const layers = [];

      const satOpacity = 1;

      // 1. Earth sphere + polar caps (fills >85° Web Mercator gaps seamlessly)
      if (this.is3D) {
        layers.push(
          new global.deck.GeoJsonLayer({
            id: 'ism-earth-sphere',
            data: EARTH_SPHERE_POLYGON,
            filled: true,
            stroked: false,
            getFillColor: [18, 48, 82, 255],
            parameters: { depthTest: false },
          }),
          new global.deck.GeoJsonLayer({
            id: 'ism-south-pole-cap',
            data: {
              type: 'Feature',
              geometry: {
                type: 'Polygon',
                coordinates: [[[-180, -90], [180, -90], [180, -84.8], [-180, -84.8], [-180, -90]]],
              },
            },
            filled: true,
            stroked: false,
            getFillColor: [226, 232, 240, 255],
            parameters: { depthTest: false },
          })
        );
      }

      // 1b. Realistic Satellite Earth layer when zoomed out to globe view
      if (satOpacity > 0.01 && global.deck.TileLayer && global.deck.BitmapLayer) {
        layers.push(
          new global.deck.TileLayer({
            id: 'ism-satellite-earth',
            data: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
            minZoom: 0,
            maxZoom: 18,
            zoomOffset: 1,
            maxRequests: 12,
            refinementStrategy: 'best-available',
            tileSize: 256,
            opacity: satOpacity,
            renderSubLayers: (props) => {
              const { boundingBox } = props.tile;
              return new global.deck.BitmapLayer(props, {
                data: null,
                image: props.data,
                bounds: [boundingBox[0][0], boundingBox[0][1], boundingBox[1][0], boundingBox[1][1]],
              });
            },
          })
        );
      }

      // 2. Subtle world continents (visible when zoomed out to globe in space, hidden when satellite is active)
      if (this.worldLandGeoJson && satOpacity < 0.5) {
        layers.push(
          new global.deck.GeoJsonLayer({
            id: 'ism-world-land',
            data: this.worldLandGeoJson,
            filled: true,
            stroked: true,
            getFillColor: isSpaceView ? [16, 28, 48, 255] : [8, 12, 20, 255],
            getLineColor: isSpaceView ? [56, 189, 248, 95] : [255, 255, 255, 25],
            lineWidthMinPixels: 1,
            updateTriggers: { getFillColor: [isSpaceView], getLineColor: [isSpaceView] },
          })
        );
      }

      // 3. Subtle Google-Earth-style India outline + state borders (hidden while Earth is rotating)
      const isRotating = this.is3D && zoom <= 2.3 && !this._rotationDisabledByReset;
      if (this.indiaGeoJson && !isRotating) {
        layers.push(
          new global.deck.GeoJsonLayer({
            id: 'ism-india-outer-outline',
            visible: true,
            data: this.indiaGeoJson,
            filled: false,
            stroked: true,
            getLineColor: [255, 255, 255, 115],
            lineWidthMinPixels: 1.2,
            lineWidthMaxPixels: 1.8,
            lineJointRounded: true,
            lineCapRounded: true,
          }),
          new global.deck.GeoJsonLayer({
            id: 'ism-india-landmass',
            data: this.indiaGeoJson,
            filled: true,
            stroked: false,
            getFillColor: [0, 0, 0, 0],
          }),
          new global.deck.GeoJsonLayer({
            id: 'ism-india-state-borders',
            data: this.indiaGeoJson,
            visible: showStates,
            filled: false,
            stroked: true,
            getLineColor: [255, 255, 255, 85],
            lineWidthMinPixels: 0.9,
            lineWidthMaxPixels: 1.4,
            updateTriggers: { visible: [showStates] },
          })
        );
      }

      const maxGen = Math.max(
        ...this.sites.map((d) => (typeof d.generation_mwh === 'number' ? d.generation_mwh : d.load || 85)),
        1
      );
      const getSiteElevation = (d) => {
        const val = typeof d.generation_mwh === 'number' ? d.generation_mwh : d.load || 85;
        return 30000 + (val / maxGen) * 240000;
      };

      const pxPerDeg = (256 * Math.pow(2, zoom)) / 360;
      const nonCollidingSites = this.sites.filter((s, i) => {
        const [lon1, lat1] = s.coordinates;
        return !this.sites.some((other, j) => {
          if (i === j) return false;
          const [lon2, lat2] = other.coordinates;
          const dx = Math.abs(lon1 - lon2) * pxPerDeg;
          const dy = Math.abs(lat1 - lat2) * pxPerDeg;
          return dx < 140 && dy < 28;
        });
      });

      // 4. Subtle pulsing ring, 3D Glowing Solar Pins & non-colliding labels (hidden when globe is rotating)
      if (!isRotating) {
        layers.push(
          new global.deck.ScatterplotLayer({
          id: 'ism-site-pulse',
          data: this.sites,
          filled: false,
          stroked: true,
          lineWidthMinPixels: 1.5,
          radiusMinPixels: 6,
          radiusMaxPixels: 28,
          getPosition: (d) => d.coordinates,
          getRadius: 12000 + pulse * 40000,
          getLineColor: [tpl.onlineColor[0], tpl.onlineColor[1], tpl.onlineColor[2], Math.round((1 - pulse) * 185)],
          updateTriggers: { getRadius: [pulse], getLineColor: [pulse] },
        }),

        // 5. 3D Glowing Solar Pin (3D mode) or Flat Markers (2D mode)
        this.is3D
          ? new global.deck.IconLayer({
              id: 'ism-site-pillars',
              data: this.sites,
              pickable: true,
              sizeScale: 1,
              getPosition: (d) => d.coordinates,
              getIcon: () => ({
                url:
                  'data:image/svg+xml;utf8,' +
                  encodeURIComponent(
                    '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">' +
                      '<defs>' +
                        '<radialGradient id="gPin" cx="40%" cy="32%" r="65%">' +
                          '<stop offset="0%" stop-color="#6ee7b7"/>' +
                          '<stop offset="55%" stop-color="#10b981"/>' +
                          '<stop offset="100%" stop-color="#064e3b"/>' +
                        '</radialGradient>' +
                        '<radialGradient id="gSun" cx="50%" cy="50%" r="50%">' +
                          '<stop offset="0%" stop-color="#fef08a"/>' +
                          '<stop offset="60%" stop-color="#fbbf24"/>' +
                          '<stop offset="100%" stop-color="#d97706"/>' +
                        '</radialGradient>' +
                      '</defs>' +
                      '<path d="M32 4C19.8 4 10 13.8 10 26c0 15.2 22 34 22 34s22-18.8 22-34C54 13.8 44.2 4 32 4z" fill="url(#gPin)" stroke="#ffffff" stroke-width="2.5"/>' +
                      '<circle cx="32" cy="25" r="10.5" fill="url(#gSun)" stroke="#fef9c3" stroke-width="1.5"/>' +
                      '<text x="31" y="30.5" text-anchor="middle" font-family="Inter,Arial,sans-serif" font-weight="900" font-size="16" fill="#0f172a">T</text>' +
                      '<circle cx="38.5" cy="19.5" r="1.6" fill="#0f172a"/>' +
                    '</svg>'
                  ),
                width: 64,
                height: 64,
                anchorX: 32,
                anchorY: 60,
              }),
              getSize: 38,
              sizeMinPixels: 28,
              sizeMaxPixels: 46,
              onClick: ({ object }) => {
                if (object) this.focusSite(object);
              },
            })
          : new global.deck.ScatterplotLayer({
              id: 'ism-site-markers-2d',
              data: this.sites,
              filled: true,
              stroked: true,
              pickable: true,
              radiusMinPixels: 6,
              radiusMaxPixels: 14,
              lineWidthMinPixels: 1.5,
              getPosition: (d) => d.coordinates,
              getRadius: (d) => 12000 + ((typeof d.generation_mwh === 'number' ? d.generation_mwh : 100) / maxGen) * 18000,
              getFillColor: [...tpl.onlineColor, 220],
              getLineColor: [255, 255, 255, 220],
              onClick: ({ object }) => {
                if (object) this.focusSite(object);
              },
              updateTriggers: {
                getRadius: [this.sites.length, maxGen],
              },
            }),

        // 6. Site Name & MWp Pointers (hidden when nearby labels collide)
        new global.deck.TextLayer({
          id: 'ism-site-labels',
          data: nonCollidingSites,
          visible: !isSpaceView,
          pickable: true,
          getPosition: (d) => d.coordinates,
          getText: (d) =>
            typeof d.generation_mwh === 'number' ? `● ${d.name} • ${d.generation_mwh.toFixed(1)} MWp` : `● ${d.name}`,
          getSize: 11.5,
          getTextAnchor: 'start',
          getAlignmentBaseline: 'center',
          getPixelOffset: [18, -18],
          fontFamily: 'Inter, sans-serif',
          fontWeight: 600,
          background: true,
          backgroundPadding: [6, 3],
          getBackgroundColor: tpl.labelBg,
          getColor: tpl.labelColor,
          onClick: ({ object }) => {
            if (object) this.focusSite(object);
          },
          updateTriggers: {
            visible: [isSpaceView],
            getPosition: [this.sites.length, maxGen, this.is3D],
            getText: [this.sites.length],
          },
        })
        );
      }

      return layers;
    }

    focusSite(site) {
      this.viewState = {
        ...this.viewState,
        longitude: site.coordinates[0],
        latitude: site.coordinates[1],
        zoom: 9.2,
        transitionDuration: 1000,
        transitionInterpolator: global.deck ? new global.deck.FlyToInterpolator() : undefined,
      };
      this._syncSpaceClass(this.viewState.zoom);
      if (this.deckgl) {
        this.deckgl.setProps({ viewState: this.viewState, layers: this._buildLayers() });
      }
    }

    _bindControls() {
      if (this.btnZoomIn) {
        this.btnZoomIn.addEventListener('click', () => {
          const nextZoom = Math.min(this.viewState.maxZoom, this.viewState.zoom + 1.0);
          this.viewState = {
            ...this.viewState,
            zoom: nextZoom,
            transitionDuration: 300,
          };
          this._syncSpaceClass(nextZoom);
          if (this.deckgl) this.deckgl.setProps({ viewState: this.viewState, layers: this._buildLayers() });
        });
      }

      if (this.btnZoomOut) {
        this.btnZoomOut.addEventListener('click', () => {
          const nextZoom = Math.max(this.viewState.minZoom, this.viewState.zoom - 1.0);
          this.viewState = {
            ...this.viewState,
            zoom: nextZoom,
            transitionDuration: 300,
          };
          this._syncSpaceClass(nextZoom);
          if (this.deckgl) this.deckgl.setProps({ viewState: this.viewState, layers: this._buildLayers() });
        });
      }

      if (this.btnTilt) {
        this.btnTilt.addEventListener('click', () => {
          this.setDimensionMode(this.is3D ? '2d' : '3d');
        });
      }

      this.modeButtons.forEach((btn) => {
        btn.addEventListener('click', () => {
          const mode = btn.getAttribute('data-ism-mode') || '3d';
          this.setDimensionMode(mode);
        });
      });

      if (this.btnReset) {
        this.btnReset.addEventListener('click', () => {
          if (this._rotRaf) {
            global.cancelAnimationFrame(this._rotRaf);
            this._rotRaf = null;
          }
          this._isDragging = false;
          this._isWheeling = false;
          this._rotationDisabledByReset = true;
          const fit = this._getFitIndiaView();
          this.viewState = {
            ...fit,
            minZoom: this.is3D ? -1.2 : 2.5,
            maxZoom: 18,
            transitionDuration: 0,
          };
          this._syncSpaceClass(fit.zoom);
          if (this.deckgl) {
            this.deckgl.setProps({ viewState: this.viewState, layers: this._buildLayers() });
          }
        });
      }
    }

    _observeResize() {
      if (!global.ResizeObserver || !this.canvasEl) return;
      this.resizeObserver = new global.ResizeObserver(() => {
        if (this.deckgl && this.deckgl.redraw) {
          this.deckgl.redraw(true);
        }
      });
      this.resizeObserver.observe(this.root);
    }

    _getIstSolarState() {
      const now = new Date();
      let hours = 12;
      let minutes = 0;
      try {
        const parts = new Intl.DateTimeFormat('en-GB', {
          timeZone: 'Asia/Kolkata',
          hour: '2-digit',
          minute: '2-digit',
          hour12: false,
        }).formatToParts(now);
        const hPart = parts.find((p) => p.type === 'hour');
        const mPart = parts.find((p) => p.type === 'minute');
        hours = hPart ? parseInt(hPart.value, 10) : 12;
        minutes = mPart ? parseInt(mPart.value, 10) : 0;
      } catch (_e) {
        const utcMin = now.getUTCHours() * 60 + now.getUTCMinutes() + 330;
        hours = Math.floor((utcMin % 1440) / 60);
        minutes = utcMin % 60;
      }
      const istHourFloat = hours + minutes / 60;
      // Daylight curve peaking at 12:30 IST (0.35 floor at night so twilight rays remain visible)
      const dayAngle = ((istHourFloat - 6.5) / 12) * Math.PI;
      const rawDaylight = istHourFloat >= 6 && istHourFloat <= 18.5 ? Math.max(0, Math.sin(dayAngle)) : 0;
      const intensity = 0.35 + 0.65 * rawDaylight;
      return { istHourFloat, intensity, label: `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')} IST` };
    }

    _renderSolarSpaceScene() {
      const canvas = this.solarCanvasEl;
      if (!canvas) return;
      const width = Math.max(300, Math.round(this.root.clientWidth || 560));
      const height = Math.max(300, Math.round(this.root.clientHeight || 600));
      const dpr = Math.min(global.devicePixelRatio || 1, 2);

      if (canvas.width !== width * dpr || canvas.height !== height * dpr) {
        canvas.width = width * dpr;
        canvas.height = height * dpr;
      }

      const ctx = canvas.getContext('2d');
      if (!ctx) return;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);

      if (!this.is3D || this.viewState.zoom > SPACE_ZOOM_THRESHOLD) return;

      const { istHourFloat, intensity } = this._getIstSolarState();
      const glow = Math.max(0.65, intensity);

      // Position Sun behind the upper limb of the Earth globe according to IST
      const dayProgress = Math.max(0, Math.min(1, (istHourFloat - 6) / 12));
      const sunX = istHourFloat >= 6 && istHourFloat <= 18 ? width * (0.66 - dayProgress * 0.32) : width * 0.32;
      const sunY = istHourFloat >= 6 && istHourFloat <= 18 ? height * (0.24 - Math.sin(dayProgress * Math.PI) * 0.06) : height * 0.22;
      const sunR = 64;

      ctx.save();
      ctx.globalCompositeOperation = 'screen';

      // 1. Wide atmospheric solar corona & lens bloom
      const outerCorona = ctx.createRadialGradient(sunX, sunY, sunR * 0.5, sunX, sunY, sunR * 4.6);
      outerCorona.addColorStop(0, `rgba(255, 250, 220, ${0.85 * glow})`);
      outerCorona.addColorStop(0.18, `rgba(253, 224, 71, ${0.55 * glow})`);
      outerCorona.addColorStop(0.42, `rgba(249, 115, 22, ${0.26 * glow})`);
      outerCorona.addColorStop(0.72, `rgba(234, 88, 12, ${0.08 * glow})`);
      outerCorona.addColorStop(1, 'rgba(234, 88, 12, 0)');
      ctx.fillStyle = outerCorona;
      ctx.beginPath();
      ctx.arc(sunX, sunY, sunR * 4.6, 0, Math.PI * 2);
      ctx.fill();

      // 2. Inner radiant chromosphere ring
      const innerCorona = ctx.createRadialGradient(sunX, sunY, sunR * 0.85, sunX, sunY, sunR * 1.85);
      innerCorona.addColorStop(0, `rgba(255, 255, 255, ${0.95 * glow})`);
      innerCorona.addColorStop(0.35, `rgba(254, 240, 138, ${0.72 * glow})`);
      innerCorona.addColorStop(0.75, `rgba(251, 146, 60, ${0.25 * glow})`);
      innerCorona.addColorStop(1, 'rgba(251, 146, 60, 0)');
      ctx.fillStyle = innerCorona;
      ctx.beginPath();
      ctx.arc(sunX, sunY, sunR * 1.85, 0, Math.PI * 2);
      ctx.fill();

      // 3. Realistic 3D-shaded photosphere disc (bright white-gold center with warm limb darkening)
      const sphere = ctx.createRadialGradient(
        sunX - sunR * 0.18,
        sunY - sunR * 0.18,
        sunR * 0.08,
        sunX,
        sunY,
        sunR
      );
      sphere.addColorStop(0, '#ffffff');
      sphere.addColorStop(0.45, '#fef9c3');
      sphere.addColorStop(0.78, '#fbbf24');
      sphere.addColorStop(0.95, '#f97316');
      sphere.addColorStop(1, 'rgba(234, 88, 12, 0.2)');
      ctx.fillStyle = sphere;
      ctx.beginPath();
      ctx.arc(sunX, sunY, sunR, 0, Math.PI * 2);
      ctx.fill();

      // 4. Subtle, faded natural sunlight wash falling gently across space toward Earth
      const lightWash = ctx.createRadialGradient(sunX, sunY, sunR, width * 0.5, height * 0.52, Math.max(width, height) * 0.72);
      lightWash.addColorStop(0, `rgba(255, 248, 220, ${0.14 * glow})`);
      lightWash.addColorStop(0.45, `rgba(253, 224, 130, ${0.055 * glow})`);
      lightWash.addColorStop(1, 'rgba(253, 224, 130, 0)');
      ctx.fillStyle = lightWash;
      ctx.fillRect(0, 0, width, height);

      ctx.restore();
    }

    _animate() {
      this.animTime += 0.008;
      if (this.deckgl) {
        this.deckgl.setProps({ layers: this._buildLayers() });
      }
      this._renderSolarSpaceScene();
      this.rafId = global.requestAnimationFrame(() => this._animate());
    }

    destroy() {
      if (this.rafId) global.cancelAnimationFrame(this.rafId);
      if (this.resizeObserver) this.resizeObserver.disconnect();
      if (this.deckgl && this.deckgl.finalize) this.deckgl.finalize();
    }
  }

  global.IndiaSiteMap = IndiaSiteMap;

  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-india-site-map]').forEach((el) => {
      if (!el.__indiaSiteMapInstance) {
        el.__indiaSiteMapInstance = new IndiaSiteMap(el, global.INDIA_SITE_MAP_CONFIG);
      }
    });
  });
})(window);
