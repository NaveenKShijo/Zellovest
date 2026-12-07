'use client';

import Link from 'next/link';
import { SyntheticProductForecasts } from '@/components/forecasting/SyntheticProductForecasts';
import styles from './licenses.module.css';

/** Show product forecasts for renewals in the next 120 days. */
export default function LicensesPage() {
  return <main className={styles.page}>
    <header className={styles.header}><div><span className={styles.eyebrow}>RENEWAL INTELLIGENCE</span><h1>License forecasting</h1><p>Review simulated seat forecasts for upcoming contract products.</p></div><Link className={styles.secondary} href="/renewals">View all renewals</Link></header>
    <SyntheticProductForecasts />
  </main>;
}
