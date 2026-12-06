(() => {
  const form = document.querySelector('[data-flip-calculator]');
  if (!form) return;

  const find = selector => form.querySelector(selector);
  const purchase = form.elements.purchase;
  const budget = form.elements.renovation;
  const resale = form.elements.resale;
  const basis = find('[data-basis]');
  const plan = find('[data-plan]');
  const scenario = find('[data-case]');
  const allowance = find('[data-allowance]');
  const custom = find('[data-custom]');
  const options = JSON.parse(find('[data-plan-options]').textContent);
  const status = find('[data-calculator-status]');
  const recommendation = find('[data-recommendation]');
  const offerGap = find('[data-offer-gap]');
  const unavailable = find('[data-exact-unavailable]');
  const costs = find('[data-flip-costs]');
  const ledgerBasis = find('[data-ledger-basis]');
  const askingLabel = form.dataset.stale === 'yes' ? 'At last recorded asking price' : 'At current asking price';
  const basisLabels = {asking: askingLabel, recommended: 'At recommended purchase price', entered: 'At entered purchase price'};
  const settings = () => options[plan?.value || 'saved'].cases[scenario?.value || 'Base'];
  const currency = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: 0});
  const percent = new Intl.NumberFormat('en-US', {style: 'percent', minimumFractionDigits: 1, maximumFractionDigits: 1});
  const financial = new Set(['result', 'roi', 'ledger_profit']);
  let pending, timer;

  function amount(value, cost = false) {
    if (value == null) return 'Unavailable';
    return (value < 0 || (cost && value > 0) ? '−' : '') + currency.format(Math.abs(value));
  }

  function renovationNote(result) {
    if (result.priced_scope !== null && result.renovation < result.priced_scope) {
      return `Manual override · ${currency.format(result.priced_scope)} saved scope`;
    }
    const priced = result.priced_scope === null ? 'No priced scope' : `${currency.format(result.priced_scope)} saved scope`;
    return result.allowance ? `${priced} + ${currency.format(result.allowance)} general allowance` : priced;
  }

  function costRow(line, result) {
    const row = document.createElement('div');
    const term = document.createElement('dt');
    const value = document.createElement('dd');
    term.textContent = line.label;
    if (line.renovation) {
      const note = document.createElement('small');
      note.textContent = renovationNote(result);
      term.append(note);
    }
    value.textContent = line.amount === null ? 'Unknown' : amount(line.amount, true);
    row.append(term, value);
    return row;
  }

  function render(result) {
    for (const field of form.querySelectorAll('[data-value]')) {
      const name = field.dataset.value;
      const value = result[name];
      field.textContent = name === 'roi' ? percent.format(value)
        : name === 'offer' && value === null ? 'Target not achievable' : amount(value);
      if (name === 'offer') field.classList.toggle('offer-unavailable', value === null);
      if (financial.has(name)) {
        field.classList.toggle('investment-loss', value < 0);
        field.classList.toggle('investment-gain', value > 0);
      }
    }
    recommendation.hidden = false;
    find('[data-no-resale]').hidden = true;
    offerGap.hidden = result.gap === null;
    offerGap.textContent = result.gap ? `${amount(Math.abs(result.gap))} ${result.gap < 0 ? 'below' : 'above'} asking` : 'At asking price';
    unavailable.hidden = result.offer !== null;
    unavailable.textContent = result.break_even === null
      ? 'No positive break-even purchase price under these assumptions.'
      : 'No positive purchase price meets the selected profit target.';
    find('[data-loss-note]').hidden = result.result >= 0;
    ledgerBasis.textContent = result.ledger_price === null
      ? 'Recommended-price breakdown unavailable.' : `${basisLabels[result.basis]} · ${amount(result.ledger_price)}`;
    costs.replaceChildren(...result.costs.map(line => costRow(line, result)));
    find('[data-ledger-totals]').hidden = result.ledger_price === null;
    find('[data-holding]').textContent = `${form.elements.months.value}-month hold`;
    const scope = find('[data-scope-budget]');
    if (scope) scope.textContent = `${amount(result.allowance)} general renovation allowance within the ${amount(result.renovation)} total budget.`;
  }

  function receiveInput(event) {
    if (event.target === plan || event.target === scenario) {
      const band = settings();
      if (band.resale != null) resale.value = band.resale;
      budget.value = band.renovation;
      allowance.value = 'budget';
    }
    if (event.target === purchase) basis.value = 'entered';
    if (event.target === budget) allowance.value = 'budget';
    if (event.target === allowance || event.target === custom) {
      if (allowance.value !== 'budget') {
        const extra = allowance.value === 'custom' ? custom.value : allowance.value;
        budget.value = extra === '' ? '' : (settings().priced_scope ?? 0) + Number(extra);
      }
    }
    const customActive = allowance.value === 'custom';
    find('[data-custom-wrap]').hidden = !customActive;
    custom.disabled = !customActive;
    for (const details of form.querySelectorAll('[data-plan-details]')) {
      details.hidden = details.dataset.planDetails !== plan.value;
    }
    pending?.abort();
    clearTimeout(timer);
    pending = new AbortController();
    const controller = pending;
    timer = setTimeout(() => recalculate(controller), 70);
  }

  async function recalculate(controller) {
    status.hidden = true;
    if (!form.checkValidity()) {
      recommendation.hidden = true;
      status.textContent = 'Enter valid amounts to calculate a recommendation.';
      status.hidden = false;
      return;
    }
    const inputs = Object.fromEntries(new FormData(form));
    try {
      const response = await fetch(form.dataset.flipCalculator, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, signal: controller.signal,
        body: JSON.stringify({recommendation: true, inputs, asking: form.dataset.asking,
          priced_scope: settings().priced_scope, basis: basis.value}),
      });
      const result = await response.json();
      if (controller.signal.aborted) return;
      if (!response.ok) throw new Error(result.error || 'Scenario unavailable.');
      render(result);
    } catch (error) {
      if (controller.signal.aborted) return;
      recommendation.hidden = true;
      status.textContent = error.message || 'Scenario calculation is temporarily unavailable.';
      status.hidden = false;
    }
  }

  form.addEventListener('submit', event => event.preventDefault());
  form.addEventListener('input', receiveInput);
})();
