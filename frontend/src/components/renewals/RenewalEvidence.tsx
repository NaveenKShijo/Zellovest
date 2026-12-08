'use client';
import React, { useEffect, useState } from 'react';
import Link from 'next/link';
import { useApi, type SyntheticForecastLine } from '@/lib/api';
import { latestForecasts } from '@/lib/forecastView';
import type { ContractHistory, PersistedSeatForecast, UpcomingRenewal } from '@/types';
import styles from './RenewalLeverageModal.module.css';
/** Show source-backed commercial history and separately scoped forecasts. */
export function RenewalEvidence({ renewal }: { renewal: UpcomingRenewal }) {
  const api = useApi();
  const [history, setHistory] = useState<ContractHistory | null>(null);
  const [forecasts, setForecasts] = useState<PersistedSeatForecast[]>([]);
  const [productForecasts, setProductForecasts] = useState<SyntheticForecastLine[]>([]);
  const [historyState, setHistoryState] = useState('Loading contract history…');
  const [forecastState, setForecastState] = useState('Loading forecasts…');
  const [productForecastState, setProductForecastState] = useState('Loading contract line forecasts…');
  useEffect(() => {
    let active = true;
    api.contracts.history(renewal.contractId).then((data) => { if (active) { setHistory(data); setHistoryState(''); } }).catch(() => { if (active) setHistoryState('Contract history could not be loaded.'); });
    api.negotiation.seatForecasts().then((data) => { if (active) { setForecasts(data.filter((row) => row.vendor_id === renewal.vendorId)); setForecastState(''); } }).catch(() => { if (active) setForecastState('Forecasts could not be loaded.'); });
    api.negotiation.syntheticForecasts(renewal.contractId).then((data) => { if (active) { setProductForecasts(data); setProductForecastState(''); } }).catch(() => { if (active) setProductForecastState('Contract line forecasts could not be loaded.'); });
    return () => { active = false; };
  }, [api, renewal.contractId, renewal.vendorId]);
  const latest = latestForecasts(forecasts);
  return <>
    <section className={styles.card}><span className={styles.eyebrow}>COMMERCIAL EVIDENCE</span><h3>Product, pricing and discount history</h3>
      {historyState && <p className={styles.muted}>{historyState}</p>}
      {history && !history.versions.length && <p className={styles.muted}>No versioned terms are available for this contract.</p>}
      {history?.versions.map((version) => <article className={styles.citation} key={version.id}><strong>Version {version.version_no} · {version.change_type} · effective {version.effective_from}</strong>
        {version.terms.length ? version.terms.map((term) => <p key={term.id}>{term.description || term.product_code || 'Product unspecified'}: {term.currency} {Number(term.unit_price).toLocaleString()} {term.uom ? `/ ${term.uom}` : '(billing unit unavailable)'} · Discount: {term.discount_pct == null ? 'not recorded' : `${term.discount_pct}%`} · {term.effective_from}{term.effective_to ? ` to ${term.effective_to}` : ''}</p>) : <p>No pricing lines recorded.</p>}
        {version.source_document_id && <Link href={`/documents/${encodeURIComponent(version.source_document_id)}`}>View source document ↗</Link>}
      </article>)}
      <p className={styles.muted}>Review amendments, quantities and billing units before comparing prices.</p>
    </section>
    <section className={styles.card}><span className={styles.eyebrow}>LICENSE DEMAND</span><p className={styles.muted}>Usage telemetry by product and department is not available here. Contract line simulations and vendor-level model forecasts have different scopes.</p><h3>Seat forecasts</h3>
      {productForecastState && <p className={styles.muted}>{productForecastState}</p>}
      {!productForecastState && productForecasts.length > 0 && <>
        <h4>Contract line forecasts</h4>
        <p className={styles.muted}>These simulated demo values match the contract line forecasts on License forecasting. They do not represent measured usage for your organization.</p>
        {productForecasts.map((line) => <article className={styles.citation} key={line.contract_line_id}>
          <strong>{line.product_name} · renewal {line.renewal_date}</strong>
          {line.forecast ? <><p>{line.forecast.current_seats} simulated current seats · {line.forecast.recommended_seats} recommended seats</p><span>Forecast: {line.forecast.forecast_date} · Horizon: {line.forecast.horizon_days} days · Model: {line.forecast.model_version}</span></> : <p>No forecast calculated for this contract line yet.</p>}
        </article>)}
        <Link href="/licenses">Review license forecasts ↗</Link>
      </>}
      {forecastState && <p className={styles.muted}>{forecastState}</p>}
      {!productForecastState && !forecastState && !productForecasts.length && !latest.length && <p className={styles.muted}>No contract line or vendor-level forecast is available yet.</p>}
      {latest.length > 0 && <><h4>Vendor-level model forecasts</h4><p className={styles.muted}>These forecasts summarize a vendor across departments and do not identify a specific product or renewal. Confirm scope and forecast horizon before using them for this contract.</p>{latest.map((row) => <article className={styles.citation} key={row.id}><strong>{row.department || 'All departments'} · forecast {row.forecast_date}</strong><p>{row.current_seats} current seats · {row.recommended_seats} recommended seats</p><span>Horizon: {row.retention_curve?.horizon_days == null ? 'not recorded' : `${row.retention_curve.horizon_days} days`} · Method: {row.method.replaceAll('_', ' ')} · Data quality: {row.data_quality.replaceAll('_', ' ')} · Confidence tier: {row.forecast_confidence_tier}</span></article>)}<Link href="/licenses">Review forecasts ↗</Link></>}
    </section>
  </>;
}
