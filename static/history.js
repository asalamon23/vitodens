(() => {
  const heatingFeature = 'heating.gas.consumption.heating';
  const dhwFeature = 'heating.gas.consumption.dhw';
  const root = document.getElementById('gasHistory');
  if (!root) return;

  const timezone = root.dataset.timezone || 'UTC';
  const startInput = document.getElementById('historyStart');
  const endInput = document.getElementById('historyEnd');
  const periodInput = document.getElementById('historyPeriod');
  const status = document.getElementById('historyStatus');
  const dateFormatter = new Intl.DateTimeFormat(undefined, {
    dateStyle: 'short',
    timeZone: timezone
  });
  let latestData = null;

  function dateInTimezone(value) {
    const parts = new Intl.DateTimeFormat('en-CA', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      timeZone: timezone
    }).formatToParts(value);
    const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
    return `${fields.year}-${fields.month}-${fields.day}`;
  }

  function addDays(value, days) {
    const [year, month, day] = value.split('-').map(Number);
    const date = new Date(Date.UTC(year, month - 1, day + days));
    return date.toISOString().slice(0, 10);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function showEmpty(container, text) {
    container.replaceChildren(el('div', 'history-empty', text));
  }

  function drawSnapshots(container, samples, unit) {
    const wrapper = el('div', '');
    const note = el('p', '', `Consumption (${unit || 'unit not reported'}); X-axis is the provider's array position, not a calendar date.`);
    const canvas = document.createElement('canvas');
    canvas.setAttribute('role', 'img');
    canvas.setAttribute('aria-label', `Gas consumption values by API array position, unit ${unit || 'not reported'}`);
    wrapper.append(note, canvas);
    const legend = el('div', 'history-legend');
    wrapper.appendChild(legend);
    container.appendChild(wrapper);

    const values = samples.flatMap(sample => sample.values);
    const minimum = Math.min(0, ...values);
    let maximum = Math.max(0, ...values);
    if (minimum === maximum) maximum = minimum + 1;
    const margin = {left: 52, right: 12, top: 12, bottom: 30};
    const height = 230;
    const width = Math.max(260, Math.floor(container.clientWidth || 600));
    const plotWidth = width - margin.left - margin.right;
    const plotHeight = height - margin.top - margin.bottom;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = width * ratio;
    canvas.height = height * ratio;
    canvas.style.height = `${height}px`;
    const context = canvas.getContext('2d');
    context.scale(ratio, ratio);
    context.clearRect(0, 0, width, height);
    context.font = '11px sans-serif';
    context.fillStyle = '#b9c0ca';
    context.strokeStyle = '#505865';
    context.lineWidth = 1;

    for (let tick = 0; tick <= 4; tick++) {
      const y = margin.top + (plotHeight * tick / 4);
      const value = maximum - ((maximum - minimum) * tick / 4);
      context.beginPath();
      context.moveTo(margin.left, y);
      context.lineTo(width - margin.right, y);
      context.stroke();
      context.textAlign = 'right';
      context.fillText(Number(value.toPrecision(4)).toLocaleString(), margin.left - 7, y + 4);
    }

    const maxIndex = Math.max(1, ...samples.map(sample => sample.values.length - 1));
    samples.forEach((sample, sampleIndex) => {
      const color = `hsl(${(sampleIndex * 137.5) % 360} 78% 68%)`;
      context.strokeStyle = color;
      context.lineWidth = 2;
      context.beginPath();
      sample.values.forEach((value, index) => {
        const x = margin.left + plotWidth * index / maxIndex;
        const y = margin.top + plotHeight * (maximum - value) / (maximum - minimum);
        if (index === 0) context.moveTo(x, y);
        else context.lineTo(x, y);
      });
      context.stroke();

      const item = el('span');
      const marker = el('i');
      marker.style.backgroundColor = color;
      const captured = new Date(sample.captured_at);
      item.append(marker, document.createTextNode(dateFormatter.format(captured) + (sample.read_at ? ` · API read ${sample.read_at}` : '')));
      legend.appendChild(item);
    });

    context.textAlign = 'left';
    context.fillText('1', margin.left, height - 7);
    context.textAlign = 'right';
    context.fillText(String(maxIndex + 1), width - margin.right, height - 7);
    context.textAlign = 'center';
    context.fillText('API array position (no per-value dates)', margin.left + plotWidth / 2, height - 7);
  }

  function renderFeature(containerId, feature, support, period, samples) {
    const container = document.getElementById(containerId);
    container.replaceChildren();
    const matches = samples.filter(sample => sample.feature === feature && sample.period === period);
    if (!matches.length) {
      if (support[feature] === false) {
        showEmpty(container, 'This device did not expose this gas-consumption feature in the latest status response.');
        return;
      }
      if (support[feature] !== true) {
        showEmpty(container, 'Connect and refresh status to check whether this device exposes this feature.');
        return;
      }
      showEmpty(container, `No ${period} samples were saved in this date range. History begins with successful status fetches.`);
      return;
    }

    if (support[feature] === false) {
      container.appendChild(el('p', 'history-empty', 'This feature is no longer available from the latest status response; showing previously saved samples.'));
    }
    const groups = new Map();
    for (const sample of matches) {
      const unit = sample.unit || '';
      if (!groups.has(unit)) groups.set(unit, []);
      groups.get(unit).push(sample);
    }
    for (const [unit, group] of groups) drawSnapshots(container, group, unit);
    container.appendChild(el('p', '', `${matches.length} saved snapshot${matches.length === 1 ? '' : 's'} in the selected range.`));
  }

  function render() {
    if (!latestData) return;
    const period = periodInput.value;
    renderFeature('heatingHistoryChart', heatingFeature, latestData.support || {}, period, latestData.samples || []);
    renderFeature('dhwHistoryChart', dhwFeature, latestData.support || {}, period, latestData.samples || []);
  }

  async function refreshGasHistory(collectionError) {
    const start = startInput.value;
    const end = endInput.value;
    if (!start || !end) {
      status.textContent = 'Choose a start and end date.';
      return;
    }
    status.textContent = 'Loading saved gas-consumption history…';
    try {
      const query = new URLSearchParams({start, end});
      const response = await fetch(`/api/history?${query}`);
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Could not load history');
      latestData = data;
      status.textContent = collectionError || `Capture dates use ${data.timezone || timezone}. The selected range is inclusive.`;
      render();
    } catch (error) {
      latestData = null;
      const message = collectionError ? `${collectionError} ${error.message}` : error.message;
      status.textContent = message;
      showEmpty(document.getElementById('heatingHistoryChart'), message);
      showEmpty(document.getElementById('dhwHistoryChart'), message);
    }
  }

  const today = dateInTimezone(new Date());
  endInput.value = today;
  startInput.value = addDays(today, -29);
  document.querySelectorAll('.historyTimezone').forEach(node => {
    node.textContent = timezone;
  });
  document.getElementById('historyLoad').addEventListener('click', refreshGasHistory);
  periodInput.addEventListener('change', render);
  window.addEventListener('resize', render);
  window.refreshGasHistory = refreshGasHistory;
  refreshGasHistory();
})();
