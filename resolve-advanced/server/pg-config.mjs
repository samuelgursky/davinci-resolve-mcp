/**
 * Connection settings for a Postgres (studio) project library.
 *
 * The caller names the host, so the caller could name any host. PGPASSWORD belongs to the
 * operator and is meant for one server: it is used only when the caller's host and port are the
 * ones the operator configured in PGHOST and PGPORT. With no PGHOST that server is this machine,
 * as it is for every Postgres client. Anywhere else the caller passes its own password.
 *
 * Refusing matters, not just leaving the password out: the `pg` client and pg_dump both read
 * PGPASSWORD themselves when they are given no password.
 */

const DEFAULT_PORT = 5432;

const THIS_MACHINE = new Set(['localhost', '127.0.0.1', '::1']);

/** Host names ignore case; a path to a socket folder does not. This machine has several names. */
function sameHost(a, b) {
  if (a.startsWith('/')) return a === b;
  const [x, y] = [a.toLowerCase(), b.toLowerCase()];
  return x === y || (THIS_MACHINE.has(x) && THIS_MACHINE.has(y));
}

function isOperatorServer(host, port) {
  return sameHost(host, process.env.PGHOST || 'localhost') && Number(port) === Number(process.env.PGPORT || DEFAULT_PORT);
}

/** Normalize caller connection params (accepts Resolve's IpAddress/DbName aliases). */
export function pgConfig(pg = {}) {
  const cfg = {
    host: pg.host || pg.IpAddress,
    port: pg.port || DEFAULT_PORT,
    user: pg.user || 'postgres',
    // An empty password counts as none, because pg replaces it with PGPASSWORD.
    // None at all → pg looks in the operator's .pgpass, which is kept per host.
    password: pg.password || undefined,
    database: pg.database || pg.DbName,
  };
  if (!cfg.host) throw new Error('postgres: provide host (or IpAddress)');
  if (!cfg.database) throw new Error('postgres: provide database (or DbName)');
  if (cfg.password === undefined && process.env.PGPASSWORD) {
    if (!isOperatorServer(String(cfg.host), cfg.port)) {
      const error = new Error(
        `postgres: no password was given for ${cfg.host}:${cfg.port}, and this server's PGPASSWORD is only used for the ` +
          'host set in PGHOST, or this machine when that is not set (and the port in PGPORT, default 5432). Pass postgres.password for this host, or set PGHOST ' +
          "to it in the server's environment if it is the library PGPASSWORD belongs to.",
      );
      error.code = 'PG_PASSWORD_HOST_MISMATCH';
      throw error;
    }
    cfg.password = process.env.PGPASSWORD;
  }
  return cfg;
}
