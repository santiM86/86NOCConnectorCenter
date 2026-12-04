import { Link, Navigate, useLocation, useParams } from "react-router-dom";
import { MagnifyingGlass } from "@phosphor-icons/react";

export const ClientsIdRedirect = () => {
  const { clientId } = useParams();
  const { search, hash } = useLocation();
  return <Navigate to={`/client/${clientId}${search}${hash}`} replace />;
};

export default function NotFoundPage() {
  const { pathname } = useLocation();
  return (
    <div className="min-h-[60vh] flex items-center justify-center p-6" data-testid="not-found-page">
      <div className="max-w-md text-center space-y-4">
        <MagnifyingGlass size={40} className="mx-auto text-[var(--text-muted)]" />
        <h1 className="text-2xl font-bold text-[var(--text-primary)]">Pagina non trovata</h1>
        <p className="text-sm text-[var(--text-muted)]">
          L'indirizzo <span className="font-mono text-[var(--text-secondary)]" data-testid="not-found-path">{pathname}</span> non esiste.
        </p>
        <Link to="/" className="inline-block rounded-lg border border-[var(--bg-border)] px-4 py-2 text-sm text-[var(--text-primary)] hover:bg-[var(--bg-hover)] transition-colors" data-testid="not-found-home-link">
          Torna alla dashboard
        </Link>
      </div>
    </div>
  );
}
