import React from "react";
import { Alert, BodyShort, Heading, Link, Provider } from "@navikt/ds-react";
import { en } from "@navikt/ds-react/locales";
import "@navikt/ds-css";
import "./theme.css";

export function Shell({ area, children }) {
  const statusLink = typeof location !== "undefined" && location.protocol === "https:" && location.port === "8443"
    ? `https://${location.hostname}/` : null;
  // Aksel defaults to Norwegian text ("Legg til …" in pickers, "Lukk" in dialogs).
  return <Provider locale={en}><div className="site-shell" data-color-scheme="light">
    <header><div className="header-inner">
       <a className="brand" href="/">tokens/4/patches</a>
       {area === "status" && <span className="edition">Public status</span>}
      {area !== "status" && <nav className="site-nav" aria-label="Admin navigation">
        <a href="/" aria-current={area === "admin" ? "page" : undefined}>Targets</a>
        <a href="/findings.html" aria-current={area === "findings" ? "page" : undefined}>Findings</a>
        {statusLink && <a href={statusLink}>Public status</a>}
      </nav>}
    </div></header>
    <main className="main-content">{children}</main>
  </div></Provider>;
}

export function PageIntro({ title, description, action, className = "" }) {
  return <div className={`page-intro ${className}`}><div><Heading level="1" size="xlarge">{title}</Heading>{description && <BodyShort className="intro-text">{description}</BodyShort>}</div>{action}</div>;
}

export function Panel({ title, description, children, className = "", action }) {
  return <section className={`panel ${className}`}>
    {(title || description || action) && <div className="panel-heading"><div>{title && <Heading level="2" size="medium">{title}</Heading>}{description && <BodyShort className="muted">{description}</BodyShort>}</div>{action}</div>}
    {children}
  </section>;
}

export function Notice({ message }) {
  return message ? <Alert variant={message.error ? "error" : "success"} size="small" role="status">{message.text}</Alert> : null;
}

export function ExternalLink({ href, children }) {
  return <Link href={href} target="_blank" rel="noreferrer noopener">{children}</Link>;
}

const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
export const formatUsd = amount => usd.format(amount);

export function SpendTotal({ amount, loading }) {
  return <dl className="spend-total">
    <dt>Estimated total spend</dt>
    <dd>{loading ? "Loading" : Number.isFinite(amount) ? formatUsd(amount) : "Unavailable"}</dd>
    <dd className="spend-note">Recorded OpenRouter estimates in USD</dd>
  </dl>;
}
