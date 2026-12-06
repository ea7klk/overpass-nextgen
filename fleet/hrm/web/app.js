(() => {
  const PREFIX = 'communication:amateur_radio';

  const ICON_DEFS = {
    beacon: { label: 'Beacon', color: '#d78518', svg: '<path d="M12 20V9"/><path d="m7.5 20 4.5-11 4.5 11"/><path d="M9 16h6"/><path d="M9.2 6.7a4 4 0 0 1 5.6 0"/><path d="M6.3 4a8.1 8.1 0 0 1 11.4 0"/>' },
    callsign: { label: 'Callsign', color: '#7464bf', svg: '<rect x="4" y="5" width="16" height="14" rx="2"/><circle cx="9" cy="10" r="2"/><path d="M6.5 16a2.5 2.5 0 0 1 5 0M14 9h3M14 13h3"/>' },
    digipeater: { label: 'Digipeater', color: '#168995', svg: '<circle cx="5" cy="12" r="2"/><circle cx="19" cy="6" r="2"/><circle cx="19" cy="18" r="2"/><path d="m7 11 10-4M7 13l10 4M12 9v6"/><circle cx="12" cy="12" r="1.5"/>' },
    echolink: { label: 'EchoLink', color: '#357cc4', svg: '<path d="M9 8H7a5 5 0 0 0 0 10h2M15 8h2a5 5 0 0 1 0 10h-2M8 13h8"/><path d="M12 3v2M4 5l1.5 1.5M20 5l-1.5 1.5"/>' },
    link: { label: 'Link', color: '#60798b', svg: '<path d="M10 13.5 8.5 15a4 4 0 0 1-5.7-5.7l3-3a4 4 0 0 1 5.7 0"/><path d="m14 10.5 1.5-1.5a4 4 0 0 1 5.7 5.7l-3 3a4 4 0 0 1-5.7 0"/><path d="m8.5 15 7-7"/>' },
    pota: { label: 'Parks on the Air', color: '#258153', svg: '<path d="m12 3 5 7h-3l4 6h-5v5h-2v-5H6l4-6H7z"/><path d="M4 21h16"/>' },
    repeater: { label: 'Repeater', color: '#bd5140', svg: '<path d="M12 20V9"/><path d="m8 20 4-11 4 11"/><path d="M9 16h6"/><path d="M5 8a10 10 0 0 1 14 0"/><path d="m5 4 1 4 4-1M19 16a10 10 0 0 1-14 0"/><path d="m19 20-1-4-4 1"/>' },
    sdr: { label: 'Software-defined radio', color: '#8b58b2', svg: '<path d="M3 12h3l2-5 3 10 3-8 2 5h5"/><path d="M4 5h3M17 19h3"/>' },
    sota: { label: 'Summits on the Air', color: '#547fa8', svg: '<path d="m3 19 6-10 3 4 3-6 6 12z"/><path d="m7 19 2-3 2 3M14 19l1-2 2 2"/>' },
    wca: { label: 'World Castles Award', color: '#916b43', svg: '<path d="M4 20V8h3V5h3v3h4V5h3v3h3v12z"/><path d="M9 20v-5h6v5M4 12h16"/>' },
    wwff: { label: 'World Wide Flora & Fauna', color: '#598b46', svg: '<path d="M20 4c-8 0-14 3-14 9a5 5 0 0 0 5 5c6 0 9-6 9-14Z"/><path d="M4 21c3-6 7-9 13-13"/><path d="M8 16h4M13 11v4"/>' },
    radio: { label: 'Amateur radio', color: '#168f87', svg: '<circle cx="12" cy="13" r="3"/><path d="M12 10V4M8 20h8M9 17l-1 3M15 17l1 3M7 8a7 7 0 0 1 10 0M4 5a11 11 0 0 1 16 0"/>' },
  };

  function categoryKind(key) {
    const suffix = key === PREFIX ? '' : key.slice(PREFIX.length + 1);
    const first = suffix.split(':')[0].toLowerCase();
    return ({
      beacon: 'beacon',
      callsign: 'callsign',
      digipeater: 'digipeater',
      echolinkid: 'echolink',
      link: 'link',
      pota: 'pota',
      repeater: 'repeater',
      sdr: 'sdr',
      sota: 'sota',
      wca: 'wca',
      wwff: 'wwff',
    })[first] || 'radio';
  }

  function iconSvg(key, className) {
    const icon = ICON_DEFS[categoryKind(key)];
    return '<svg class="' + className + '" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + icon.svg + '</svg>';
  }

  function markerCategoryKey(element) {
    const tags = element.tags || {};
    const matching = config.allowedTagKeys.filter((key) =>
      selectedKeys.has(key) && Object.prototype.hasOwnProperty.call(tags, key)
    );
    matching.sort((a, b) => b.length - a.length || a.localeCompare(b));
    return matching[0] || PREFIX;
  }

  const STORAGE_KEYS = { selected: 'hamradiomap.selectedSubtypes', view: 'hamradiomap.mapView' };
  const status = document.querySelector('#status');
  const statusText = document.querySelector('#status-text');
  const subtypeList = document.querySelector('#subtype-list');
  const subtypeCount = document.querySelector('#subtype-count');
  const resultCount = document.querySelector('#result-count');
  const notice = document.querySelector('#notice');
  const mapEl = document.querySelector('#map');
  const filtersPanel = document.querySelector('#filters');
  const detailsPanel = document.querySelector('#details');
  let config;
  let map;
  let markers;
  let selectedKeys = new Set();
  let activeRequest;
  let refreshTimer;
  let requestSequence = 0;
  let objectsById = new Map();
  let lastShownKeys = '';

  function setStatus(text, state = 'ready') {
    status.dataset.state = state;
    statusText.textContent = text;
  }

  function showNotice(title, message) {
    document.querySelector('#notice-title').textContent = title;
    document.querySelector('#notice-message').textContent = message;
    notice.hidden = false;
  }

  function hideNotice() { notice.hidden = true; }

  function safeJsonParse(value, fallback) {
    try { return JSON.parse(value); } catch { return fallback; }
  }

  function validateKeys(keys) {
    if (!Array.isArray(keys)) return [];
    return [...new Set(keys.filter((key) => typeof key === 'string' && (key === PREFIX || key.startsWith(`${PREFIX}:`))))].sort((a, b) => a.localeCompare(b));
  }

  function subtypeName(key) {
    return key === PREFIX ? 'Base tag' : key.slice(PREFIX.length + 1).replaceAll(':', ' · ');
  }

  function savedSelections(allowed) {
    const saved = safeJsonParse(localStorage.getItem(STORAGE_KEYS.selected) || 'null', null);
    return Array.isArray(saved) ? new Set(saved.filter((key) => allowed.includes(key))) : new Set(allowed);
  }

  function persistSelections() {
    localStorage.setItem(STORAGE_KEYS.selected, JSON.stringify([...selectedKeys]));
  }

  function renderSubtypes() {
    subtypeList.replaceChildren();
    const allowed = config.allowedTagKeys;
    subtypeCount.textContent = `${allowed.length} ${allowed.length === 1 ? 'type' : 'types'}`;
    if (!allowed.length) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = 'No tag types are enabled in the deployment configuration.';
      subtypeList.append(empty);
      return;
    }

    for (const key of allowed) {
      const label = document.createElement('label');
      label.className = 'subtype-option';
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.value = key;
      checkbox.checked = selectedKeys.has(key);
      checkbox.addEventListener('change', () => {
        if (checkbox.checked) selectedKeys.add(key); else selectedKeys.delete(key);
        persistSelections();
        scheduleRefresh();
      });
      const categoryIcon = document.createElement('span');
      categoryIcon.className = 'subtype-icon';
      categoryIcon.style.setProperty('--category-color', ICON_DEFS[categoryKind(key)].color);
      categoryIcon.innerHTML = iconSvg(key, 'category-glyph');
      categoryIcon.setAttribute('aria-hidden', 'true');
      const textWrap = document.createElement('span');
      textWrap.className = 'subtype-label';
      const title = document.createElement('strong');
      title.textContent = subtypeName(key);
      const machineKey = document.createElement('code');
      machineKey.textContent = key;
      textWrap.append(title, machineKey);
      label.append(checkbox, categoryIcon, textWrap);
      subtypeList.append(label);
    }
  }

  function updateSelectionButtons() {
    document.querySelectorAll('.subtype-option input').forEach((input) => { input.checked = selectedKeys.has(input.value); });
  }

  function setSelections(keys) {
    selectedKeys = new Set(keys);
    persistSelections();
    updateSelectionButtons();
    scheduleRefresh();
  }

  function buildQuery(keys, bounds, output) {
    const south = bounds.getSouth().toFixed(6);
    const west = bounds.getWest().toFixed(6);
    const north = bounds.getNorth().toFixed(6);
    const east = bounds.getEast().toFixed(6);
    const bbox = `${south},${west},${north},${east}`;
    const union = keys.map((key) => `  nwr[${JSON.stringify(key)}](${bbox});`).join('\n');
    return `[out:json][timeout:25];\n(\n${union}\n);\n${output};`;
  }

  // The GeoJSON endpoint sits beside the interpreter on the same host, so one
  // config value is enough and the map is never pointed at two servers.
  function geojsonUrl() {
    const base = (config && config.overpassUrl) || 'https://overpass-next.ea7klk.es/api/interpreter';
    return String(base).replace(/\/interpreter\/?$/, '/geojson');
  }

  // The shim answers a FeatureCollection; the marker code works on elements.
  // This is the whole adapter: geometry for `out center` is a Point, and the
  // tags are already on the feature.
  function featureToElement(feature) {
    const props = feature.properties || {};
    const geometry = feature.geometry || {};
    const element = { type: props.type, id: props.id, tags: props.tags || {} };
    if (geometry.type === 'Point' && Array.isArray(geometry.coordinates)) {
      element.lon = geometry.coordinates[0];
      element.lat = geometry.coordinates[1];
    } else if (props.bounds) {
      element.bounds = props.bounds;
      element.center = {
        lat: (props.bounds.minlat + props.bounds.maxlat) / 2,
        lon: (props.bounds.minlon + props.bounds.maxlon) / 2,
      };
    }
    return element;
  }

  async function fetchGeojson(query, signal) {
    const response = await fetch(geojsonUrl(), {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8', Accept: 'application/geo+json' },
      body: `data=${encodeURIComponent(query)}`,
      signal,
    });
    if (!response.ok) {
      const error = new Error(`Overpass returned HTTP ${response.status}.`);
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  function bboxAreaKm2(bounds) {
    const height = 111.32 * Math.abs(bounds.getNorth() - bounds.getSouth());
    const midLat = (bounds.getNorth() + bounds.getSouth()) / 2;
    const width = 111.32 * Math.max(0.03, Math.cos(midLat * Math.PI / 180)) * Math.abs(bounds.getEast() - bounds.getWest());
    return height * width;
  }

  async function overpass(query, signal) {
    const response = await fetch(config.overpassUrl, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8', Accept: 'application/json' },
      body: `data=${encodeURIComponent(query)}`,
      signal,
    });
    if (!response.ok) {
      const err = new Error(`Overpass returned HTTP ${response.status}.`);
      err.status = response.status;
      throw err;
    }
    return response.json();
  }

  function queryCount(result) {
    const count = result?.elements?.find((element) => element.type === 'count');
    if (!count?.tags) return NaN;
    return Number(count.tags.total ?? Number(count.tags.nodes || 0) + Number(count.tags.ways || 0) + Number(count.tags.relations || 0));
  }

  function getElementPosition(element) {
    if (Number.isFinite(element.lat) && Number.isFinite(element.lon)) return [element.lat, element.lon];
    if (Number.isFinite(element.center?.lat) && Number.isFinite(element.center?.lon)) return [element.center.lat, element.center.lon];
    if (Number.isFinite(element.bounds?.minlat) && Number.isFinite(element.bounds?.minlon) && Number.isFinite(element.bounds?.maxlat) && Number.isFinite(element.bounds?.maxlon)) {
      return [(element.bounds.minlat + element.bounds.maxlat) / 2, (element.bounds.minlon + element.bounds.maxlon) / 2];
    }
    return null;
  }

  function elementId(element) { return `${element.type}/${element.id}`; }

  function titleFor(element) {
    const tags = element.tags || {};
    return tags.name || tags.callsign || tags['communication:amateur_radio:callsign'] || `${element.type} ${element.id}`;
  }

  function markerIcon(element) {
    const categoryKey = markerCategoryKey(element);
    const definition = ICON_DEFS[categoryKind(categoryKey)];
    const icon = L.divIcon({
      className: '',
      html: '<span class="resource-marker" style="--marker-color:' + definition.color + '" role="img" aria-label="' + definition.label + '">' + iconSvg(categoryKey, 'marker-glyph') + '</span>',
      iconSize: [32, 38],
      iconAnchor: [16, 36],
      popupAnchor: [0, -34],
    });
    return L.marker(getElementPosition(element), { icon, title: titleFor(element), keyboard: true });
  }

  function textElement(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = text;
    return node;
  }

  function openDetails(element) {
    const id = elementId(element);
    const title = titleFor(element);
    document.querySelector('#details-title').textContent = title;
    detailsPanel.hidden = false;
    const content = document.querySelector('#details-content');
    content.replaceChildren();

    const summary = document.createElement('div');
    summary.className = 'detail-summary';
    summary.append(textElement('span', '', `${element.type} · OSM ID`), textElement('strong', '', id));
    content.append(summary);

    const links = document.createElement('div');
    links.className = 'detail-links';
    const osm = document.createElement('a');
    osm.href = `https://www.openstreetmap.org/${encodeURIComponent(element.type)}/${encodeURIComponent(element.id)}`;
    osm.target = '_blank'; osm.rel = 'noreferrer'; osm.textContent = 'Open in OSM ↗';
    const edit = document.createElement('a');
    edit.href = `https://www.openstreetmap.org/edit?${encodeURIComponent(element.type)}=${encodeURIComponent(element.id)}`;
    edit.target = '_blank'; edit.rel = 'noreferrer'; edit.textContent = 'Edit ↗';
    links.append(osm, edit);
    content.append(links);

    const position = getElementPosition(element);
    if (position) {
      const coordinates = textElement('div', 'detail-summary', '');
      coordinates.append(textElement('span', '', 'Map coordinates'), textElement('strong', '', `${position[0].toFixed(6)}, ${position[1].toFixed(6)}`));
      content.append(coordinates);
    }

    const tagsHeading = textElement('h3', 'tag-heading', `All tags · ${Object.keys(element.tags || {}).length}`);
    const table = document.createElement('table');
    table.className = 'tag-table';
    const body = document.createElement('tbody');
    Object.entries(element.tags || {}).sort(([a], [b]) => a.localeCompare(b)).forEach(([key, value]) => {
      const row = document.createElement('tr');
      row.append(textElement('th', '', key), textElement('td', '', value));
      body.append(row);
    });
    table.append(body);
    content.append(tagsHeading, table);
    document.querySelector('#details').scrollTop = 0;
  }

  function addObjects(elements) {
    objectsById = new Map();
    markers.clearLayers();
    const visibleMarkers = [];
    for (const element of elements) {
      const pos = getElementPosition(element);
      if (!pos || !element.tags) continue;
      objectsById.set(elementId(element), element);
      const marker = markerIcon(element);
      const popup = document.createElement('div');
      popup.className = 'resource-popup';
      popup.append(textElement('strong', '', titleFor(element)), textElement('span', '', `${element.type} · ${elementId(element)}`));
      const details = document.createElement('a');
      details.href = '#details'; details.textContent = 'View all tags →';
      details.addEventListener('click', (event) => { event.preventDefault(); openDetails(element); });
      popup.append(details);
      marker.bindPopup(popup);
      marker.on('click', () => openDetails(element));
      visibleMarkers.push(marker);
    }
    markers.addLayers(visibleMarkers);
    resultCount.textContent = `${visibleMarkers.length.toLocaleString()} ${visibleMarkers.length === 1 ? 'resource' : 'resources'}`;
    if (visibleMarkers.length === 0) resultCount.textContent = 'No resources in this view';
  }

  async function refresh() {
    if (!config || !map) return;
    const keys = [...selectedKeys].filter((key) => config.allowedTagKeys.includes(key)).sort();
    const signature = keys.join('|');
    const sequence = ++requestSequence;
    if (activeRequest) activeRequest.abort();
    if (keys.length === 0) {
      markers.clearLayers();
      resultCount.textContent = 'Select a tag type to display resources';
      setStatus('Choose a tag type', 'ready');
      hideNotice();
      return;
    }
    const bounds = map.getBounds();
    const area = bboxAreaKm2(bounds);
    if (area > config.maxBboxAreaKm2) {
      markers.clearLayers();
      resultCount.textContent = 'Zoom in to load resources';
      setStatus('Zoom in to continue', 'ready');
      showNotice('Area is too large', `This map view covers about ${Math.round(area).toLocaleString()} km². Zoom in to ${config.maxBboxAreaKm2.toLocaleString()} km² or less before searching Overpass.`);
      return;
    }
    hideNotice();
    activeRequest = new AbortController();
    const { signal } = activeRequest;
    setStatus('Checking selected area…', 'loading');
    resultCount.textContent = 'Checking area size…';
    try {
      const countData = await overpass(buildQuery(keys, bounds, 'out count'), signal);
      if (sequence !== requestSequence) return;
      const count = queryCount(countData);
      if (!Number.isFinite(count)) throw new Error('Overpass returned an unreadable result count.');
      if (count > config.maxElements) {
        markers.clearLayers();
        resultCount.textContent = `${count.toLocaleString()} possible resources`;
        setStatus('Narrow the search', 'ready');
        showNotice('Too many resources for one request', `Overpass found ${count.toLocaleString()} matching resources in this view. Zoom in or deselect some tag types. The display limit is ${config.maxElements.toLocaleString()}.`);
        return;
      }
      if (signature !== lastShownKeys) {
        lastShownKeys = signature;
      }
      setStatus(`Loading ${count.toLocaleString()} resources…`, 'loading');
      const data = await fetchGeojson(buildQuery(keys, bounds, 'out center tags'), signal);
      if (sequence !== requestSequence) return;
      if (!Array.isArray(data.features)) throw new Error('Overpass returned an unreadable data response.');
      const elements = data.features.map(featureToElement);
      addObjects(elements);
      setStatus(`${elements.length.toLocaleString()} resources shown`, 'ready');
    } catch (error) {
      if (error.name === 'AbortError' || sequence !== requestSequence) return;
      console.error('Ham Radio Map query failed:', error);
      markers.clearLayers();
      resultCount.textContent = 'Data could not be loaded';
      setStatus('Overpass request failed', 'error');
      showNotice('Could not load OpenStreetMap data', `${error.message} Try again in a moment or check the Overpass server.`);
    }
  }

  function scheduleRefresh() {
    if (refreshTimer) clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refresh, 320);
  }

  function initialMapView() {
    const saved = safeJsonParse(localStorage.getItem(STORAGE_KEYS.view) || 'null', null);
    if (Array.isArray(saved) && saved.length === 3 && saved.every(Number.isFinite)) return [saved[0], saved[1], saved[2]];
    return [37.38, -5.99, 9.5];
  }

  async function initialize() {
    try {
      const response = await fetch('/config.json', { cache: 'no-store' });
      if (!response.ok) throw new Error(`Map settings returned HTTP ${response.status}.`);
      config = await response.json();
      config.allowedTagKeys = validateKeys(config.allowedTagKeys);
      config.overpassUrl = typeof config.overpassUrl === 'string' && /^https:\/\//.test(config.overpassUrl) ? config.overpassUrl : 'https://overpass-next.ea7klk.es/api/interpreter';
      config.maxBboxAreaKm2 = Math.max(1000, Number(config.maxBboxAreaKm2) || 30000);
      config.maxElements = Math.max(100, Number(config.maxElements) || 1500);
      selectedKeys = savedSelections(config.allowedTagKeys);
      renderSubtypes();

      const [lat, lon, zoom] = initialMapView();
      map = L.map(mapEl, { zoomControl: false, preferCanvas: true }).setView([lat, lon], zoom);
      L.control.zoom({ position: 'bottomleft' }).addTo(map);
      L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noreferrer">OpenStreetMap contributors</a>',
      }).addTo(map);
      markers = L.markerClusterGroup({ chunkedLoading: true, chunkInterval: 200, chunkDelay: 10, showCoverageOnHover: false, spiderfyOnMaxZoom: true, maxClusterRadius: 48 });
      map.addLayer(markers);
      map.on('moveend', () => {
        const center = map.getCenter();
        localStorage.setItem(STORAGE_KEYS.view, JSON.stringify([center.lat, center.lng, map.getZoom()]));
        scheduleRefresh();
      });

      document.querySelector('#select-all').addEventListener('click', () => setSelections(config.allowedTagKeys));
      document.querySelector('#select-none').addEventListener('click', () => setSelections([]));
      document.querySelector('#filters-toggle').addEventListener('click', () => {
        const hidden = filtersPanel.classList.toggle('is-hidden');
        document.querySelector('#filters-toggle').setAttribute('aria-expanded', String(!hidden));
        setTimeout(() => map.invalidateSize(), 250);
      });
      document.querySelector('#close-filters').addEventListener('click', () => {
        filtersPanel.classList.add('is-hidden');
        document.querySelector('#filters-toggle').setAttribute('aria-expanded', 'false');
        setTimeout(() => map.invalidateSize(), 250);
      });
      document.querySelector('#close-details').addEventListener('click', () => { detailsPanel.hidden = true; });
      document.querySelector('#notice-close').addEventListener('click', hideNotice);
      document.querySelector('#locate-button').addEventListener('click', () => {
        if (!navigator.geolocation) { showNotice('Location is unavailable', 'This browser does not provide location services.'); return; }
        setStatus('Finding your location…', 'loading');
        navigator.geolocation.getCurrentPosition((position) => {
          map.setView([position.coords.latitude, position.coords.longitude], Math.max(12, map.getZoom()));
        }, (error) => {
          setStatus('Location unavailable', 'ready');
          showNotice('Could not get your location', error.message || 'Check browser location permission.');
        }, { enableHighAccuracy: true, timeout: 12000, maximumAge: 60000 });
      });
      setStatus('Ready', 'ready');
      refresh();
    } catch (error) {
      console.error('Ham Radio Map failed to initialize:', error);
      setStatus('Could not start map', 'error');
      showNotice('Map settings are unavailable', error.message);
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, { once: true });
  else initialize();
})();
