import { useState, useEffect, useCallback, useRef } from 'react';

// 1. Red Hat PatternFly Enterprise Scaffolding components
import { 
  PageSection, 
  Card, 
  CardHeader,
  CardBody,
  FormSelect, 
  FormSelectOption,
  Title,
  Button,
  Gallery,
  GalleryItem,
  HelperText,
  HelperTextItem,
  Checkbox,
  TextInput,
  FormGroup,
  Radio,
  Page,
  Masthead,
  MastheadMain,
  MastheadBrand,
  TextArea,
  ExpandableSection,
  Popover,
  Label
} from '@patternfly/react-core';

// 2. Structural design system icons
import { CheckCircleIcon, InfrastructureIcon, NetworkIcon, ClusterIcon, AddCircleOIcon, TrashIcon, AutomationIcon, KeyIcon, RedhatIcon, HelpIcon } from '@patternfly/react-icons';
import { highlightYamlTokens } from './highlightYaml.js';

// Core stylesheets required for official compilation layout rules
import '@patternfly/react-core/dist/styles/base.css';
import '@patternfly/react-styles/css/components/Wizard/wizard.css';
import '@patternfly/react-styles/css/components/Card/card.css';
import '@patternfly/react-styles/css/components/Page/page.css';
import '@patternfly/react-styles/css/components/Masthead/masthead.css';
import '@patternfly/react-styles/css/components/ExpandableSection/expandable-section.css';
import '@patternfly/react-styles/css/components/Popover/popover.css';
import '@patternfly/react-styles/css/components/Label/label.css';

const NODE_ROLES = ['master', 'worker', 'storage'];
const ROLE_LABELS = { master: 'Master', worker: 'Worker', storage: 'Storage' };

function selectedRoles(config = {}) {
  if (Array.isArray(config.roles)) return config.roles;
  if (config.role === 'master' || config.role === 'worker') return [config.role];
  return [];
}

function roleLabel(config) {
  const roles = selectedRoles(config);
  if (!roles.length) return 'Not chosen';
  return roles.map((role) => ROLE_LABELS[role] || role).join(', ');
}

function assignedVlan(config) {
  const enabled = config.netType === 'bond' ? config.bondVlanEnabled : config.singleVlanEnabled;
  const vlanId = config.netType === 'bond' ? config.bondVlanId : config.singleVlanId;
  const text = String(vlanId ?? '').trim();
  return enabled && text ? text : '';
}

function hostAddress(octet, machineNetworkCidr, currentIp) {
  const text = String(octet ?? '').trim();
  const network = String(machineNetworkCidr || '').split('/')[0];
  const parts = network.split('.');
  if (
    /^\d{1,3}$/.test(text)
    && Number(text) <= 255
    && parts.length === 4
    && parts.every((part) => /^\d{1,3}$/.test(part) && Number(part) <= 255)
  ) {
    return [...parts.slice(0, -1), String(Number(text))].join('.');
  }
  return currentIp || 'From IPA';
}

// Pick the node's default machine-network NIC without assuming a NIC name.
// A blueprint genesisNic is used only when this node actually reports it.
// Otherwise a node with exactly one discovered NIC gets that NIC, and a node
// with several NICs starts empty so the operator chooses ("-- Choose port --").
function defaultSingleNic(node, blueprintNic) {
  const names = (node?.inventory?.interfaces || []).map((nic) => nic?.name).filter(Boolean);
  const preferred = typeof blueprintNic === 'string' ? blueprintNic.trim() : '';
  // A placeholder has no inventory yet, so keep an operator-set blueprint NIC.
  if (preferred && (names.length === 0 || names.includes(preferred))) return preferred;
  if (names.length === 1) return names[0];
  return '';
}

function findFastestDrive(disks) {
  if (!disks || disks.length === 0) return '';
  return disks.reduce((bestDisk, disk) => {
    const score = (model) => {
      const modelLower = model.toLowerCase();
      if (modelLower.includes('nvme')) return 3;
      if (modelLower.includes('ssd')) return 2;
      return 1;
    };
    return score(disk.model) > score(bestDisk.model) ||
      (score(disk.model) === score(bestDisk.model) && disk.size > bestDisk.size)
      ? disk
      : bestDisk;
  }).serial;
}

function normalizeLinkStatus(nic) {
  const reportedStatus = nic.link_status
    ?? nic.linkStatus
    ?? nic.link_state
    ?? nic.linkState
    ?? nic.operstate
    ?? nic.state
    ?? nic.is_up
    ?? nic.has_carrier
    ?? nic.up;
  if (typeof reportedStatus === 'boolean') return reportedStatus ? 'up' : 'down';
  if (typeof reportedStatus !== 'string') return 'unknown';
  const status = reportedStatus.toLowerCase();
  if (['up', 'linkup', 'enabled', 'true', '1', 'yes'].includes(status)) return 'up';
  if (['down', 'linkdown', 'nolink', 'disabled', 'false', '0', 'no'].includes(status)) return 'down';
  return 'unknown';
}

function NicLinkIndicator({ status }) {
  const color = status === 'up' ? '#3e8635' : status === 'down' ? '#c9190b' : '#8a8d90';
  return (
    <span
      role="img"
      aria-label={`Link ${status}`}
      title={`Link ${status}`}
      style={{
        display: 'inline-block',
        width: '0.625rem',
        height: '0.625rem',
        flexShrink: 0,
        backgroundColor: color,
        borderRadius: '0.125rem',
        marginRight: '0.5rem',
        verticalAlign: 'middle'
      }}
    />
  );
}

function FieldHelp({ header, body }) {
  return (
    <Popover
      aria-label={header}
      headerContent={header}
      bodyContent={body}
      triggerAction="click"
    >
      <Button
        variant="plain"
        className="field-help-button"
        aria-label={`Help: ${header}`}
        icon={<HelpIcon />}
      />
    </Popover>
  );
}

function CardTitle({ children, helpHeader, helpBody }) {
  return (
    <div className="card-title-row">
      <Title headingLevel="h2" size="lg">{children}</Title>
      {helpHeader ? <FieldHelp header={helpHeader} body={helpBody} /> : null}
    </div>
  );
}

// Copy with a temporary off-screen <textarea> and document.execCommand('copy').
// Used when navigator.clipboard is missing (plain HTTP that is not localhost,
// for example http://<host-ip>:3003) or when writeText rejects.
function copyWithTextarea(text) {
  if (typeof document === 'undefined' || typeof document.execCommand !== 'function') return false;
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.setAttribute('aria-hidden', 'true');
  area.tabIndex = -1;
  area.style.position = 'fixed';
  area.style.top = '0';
  area.style.left = '-9999rem';
  area.style.width = '0.0625rem';
  area.style.height = '0.0625rem';
  area.style.opacity = '0';
  const previousFocus = document.activeElement;
  document.body.appendChild(area);
  let ok;
  try {
    area.focus({ preventScroll: true });
    area.select();
    area.setSelectionRange(0, area.value.length);
    ok = document.execCommand('copy') === true;
  } catch {
    ok = false;
  } finally {
    document.body.removeChild(area);
    if (previousFocus && typeof previousFocus.focus === 'function') {
      previousFocus.focus({ preventScroll: true });
    }
  }
  return ok;
}

async function copyTextToClipboard(text) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to the textarea fallback.
    }
  }
  return copyWithTextarea(text);
}

// sessionStorage helpers. Storage can throw in private or restricted contexts,
// so every access is guarded and the caller falls back to in-memory state.
function readSessionFlag(key) {
  try {
    const stored = window.sessionStorage.getItem(key);
    if (stored === 'true') return true;
    if (stored === 'false') return false;
  } catch {
    // Storage unavailable; use the default.
  }
  return null;
}

function writeSessionFlag(key, value) {
  try {
    window.sessionStorage.setItem(key, value ? 'true' : 'false');
  } catch {
    // Storage unavailable; the in-memory state still updates.
  }
}

// Boolean state that survives re-mounts (tab switches) within the browser
// session. The stored value wins over defaultValue once the operator toggles.
function useSessionFlag(key, defaultValue) {
  const [value, setValue] = useState(() => {
    const stored = readSessionFlag(key);
    return stored === null ? defaultValue : stored;
  });
  const setAndStore = useCallback((next) => {
    setValue((prev) => {
      const resolved = typeof next === 'function' ? next(prev) : next;
      writeSessionFlag(key, resolved);
      return resolved;
    });
  }, [key]);
  return [value, setAndStore];
}

function CopyButton({ text, label = 'Copy' }) {
  const [status, setStatus] = useState('');
  const timerRef = useRef(null);

  useEffect(() => () => {
    if (timerRef.current) window.clearTimeout(timerRef.current);
  }, []);

  const copyText = async () => {
    if (!text) return;
    const ok = await copyTextToClipboard(text);
    if (timerRef.current) window.clearTimeout(timerRef.current);
    if (ok) {
      setStatus('copied');
      timerRef.current = window.setTimeout(() => setStatus(''), 2000);
    } else {
      setStatus('failed');
    }
  };

  return (
    <span className="copy-row">
      <Button variant="secondary" onClick={copyText} isDisabled={!text}>
        {status === 'copied' ? 'Copied' : label}
      </Button>
      {status === 'copied' ? <span className="copy-feedback" role="status">Copied</span> : null}
      {status === 'failed' ? (
        <span className="copy-feedback copy-feedback-error" role="status">
          Copy failed. Select the text and copy it manually.
        </span>
      ) : null}
    </span>
  );
}

function hardwareSummary(inventory = {}) {
  const cores = inventory.cpus?.count || 0;
  const memoryGb = Math.round((inventory.memory?.total || 0) / 1073741824);
  const disks = (inventory.disks || []).length;
  const nics = (inventory.interfaces || []).length;
  return `${cores} cores · ${memoryGb} GB · ${disks} disks · ${nics} NICs`;
}

function hashParts(hash = window.location.hash) {
  const raw = hash.replace(/^#\/?/, '');
  const [path, query = ''] = raw.split('?');
  return { path, params: new URLSearchParams(query) };
}

function normalizeNode(node) {
  const inventory = node.inventory || {};
  const cpu = inventory.cpus || inventory.cpu || {};
  const memory = inventory.memory || {};
  const rawInterfaces = inventory.interfaces || [];
  const interfaces = Array.isArray(rawInterfaces)
    ? rawInterfaces
    : Object.entries(rawInterfaces).map(([name, details]) => ({ name, ...details }));

  return {
    ...node,
    inventory: {
      ...inventory,
      cpus: {
        count: Number(cpu.count || cpu.cores || 0),
        model: cpu.model || cpu.model_name || 'Unknown CPU'
      },
      memory: {
        total: Number(memory.total || 0) || Number(memory.physical_mb || 0) * 1024 * 1024
      },
      disks: (Array.isArray(inventory.disks) ? inventory.disks : []).map((disk, index) => ({
        ...disk,
        serial: String(disk.serial || disk.name || `disk-${index + 1}`),
        model: disk.model || 'Unknown disk',
        size: Number(disk.size || disk.size_bytes || 0)
      })),
      interfaces: interfaces.map((nic, index) => ({
        ...nic,
        name: nic.name || `interface-${index + 1}`,
        mac: nic.mac || nic.mac_address || 'MAC unavailable',
        linkStatus: normalizeLinkStatus(nic)
      }))
    }
  };
}

function defaultAnsibleHost(node) {
  const host = (node.serial_number || node.uuid.slice(0, 8))
    .toLowerCase()
    .replace(/[^a-z0-9_.-]+/g, '-')
    .replace(/^[.-]+|[.-]+$/g, '');
  return host || node.uuid.slice(0, 8);
}

function routeFromHash(hash = window.location.hash) {
  const { path, params } = hashParts(hash);
  const route = path.split('/');
  if (route[0] === 'pxe' || route[0] === 'redfish') {
    return {
      type: 'wizard',
      strategy: route[0],
      stage: ['blueprint', 'bmc', 'inventory', 'discovered', 'review'].includes(route[1])
        ? route[1]
        : 'blueprint',
      focus: params.get('focus') || '',
      node: params.get('node') || ''
    };
  }
  return { type: 'landing' };
}

function routeKey(route) {
  return route.type === 'landing' ? 'landing' : `${route.strategy}/${route.stage}`;
}

function routeHash(route) {
  if (route.type === 'landing') return '#/';
  const params = new URLSearchParams();
  if (route.focus) params.set('focus', route.focus);
  if (route.node) params.set('node', route.node);
  const query = params.toString();
  return `#/${route.strategy}/${route.stage}${query ? `?${query}` : ''}`;
}

const DEFAULT_BLUEPRINT = {
  clusterName: 'ocp-baremetal',
  baseDomain: 'ocp.internal',
  controlPlaneTopology: 'Compact',
  mirrorRegistries: ['registry.airgap.internal:5000'],
  caCertBundle: '',
  machineNetworkCidr: '192.0.2.0/24',
  dnsServers: ['192.0.2.35'],
  ntpServers: [],
  genesisHostname: 'edge',
  genesisIp: '192.0.2.35',
  // No hardware-specific NIC default: the operator picks from discovered NICs.
  genesisNic: '',
  genesisNics: [],
  genesisDisks: [],
  networkGateway: '192.0.2.1',
  mgmtNetworkCidr: '198.51.100.0/24',
  mgmtVlan: '280',
  mgmtDc01Octet: '6',
  mgmtDc02Octet: '7',
  apiVip: '',
  ingressVip: ''
};

export default function App() {
  const [nodes, setNodes] = useState([]);
  const [nodeConfigs, setNodeConfigs] = useState({});
  const [page, setPage] = useState(() => routeFromHash());
  const [inventoryStatus, setInventoryStatus] = useState('Loading hardware inventory...');
  const [inventoryError, setInventoryError] = useState('');
  const [isRefreshingInventory, setIsRefreshingInventory] = useState(false);
  const [outputDirectory, setOutputDirectory] = useState('');
  const [ansibleWorkingDir, setAnsibleWorkingDir] = useState('');
  const [newNodeName, setNewNodeName] = useState('');
  const [discoveryAssignments, setDiscoveryAssignments] = useState({});

  const [blueprint, setBlueprint] = useState(DEFAULT_BLUEPRINT);
  const blueprintRef = useRef(blueprint);
  // Keep the ref current for callbacks. Writing it during render breaks the
  // react-hooks/refs rule. This effect is declared before the effects that read it.
  useEffect(() => {
    blueprintRef.current = blueprint;
  }, [blueprint]);
  const [redfishEndpoints, setRedfishEndpoints] = useState([]);
  const [httpsEnabled, setHttpsEnabled] = useState(false);
  const [ocpInstallEnabled, setOcpInstallEnabled] = useState(false);
  const [isSavingConfiguration, setIsSavingConfiguration] = useState(false);
  const [configPreview, setConfigPreview] = useState(null);
  const [yamlView, setYamlView] = useState('');

  const navigateToPage = (nextPage, replace = false) => {
    const previousRoute = routeKey(page);
    const nextRoute = routeKey(nextPage);
    const method = replace ? 'replaceState' : 'pushState';
    window.history[method](
      { metalUiRoute: nextRoute, metalUiPrevious: replace ? null : previousRoute },
      '',
      `${window.location.pathname}${window.location.search}${routeHash(nextPage)}`
    );
    setPage(nextPage);
  };

  const navigateToStage = (stage, extras = {}) => {
    navigateToPage({
      type: 'wizard',
      strategy: page.strategy || 'pxe',
      stage,
      ...extras
    });
  };

  useEffect(() => {
    const currentPage = routeFromHash();
    window.history.replaceState(
      { ...window.history.state, metalUiRoute: routeKey(currentPage), metalUiPrevious: null },
      '',
      window.location.href
    );
    const restorePage = () => setPage(routeFromHash());
    window.addEventListener('popstate', restorePage);
    window.addEventListener('hashchange', restorePage);
    return () => {
      window.removeEventListener('popstate', restorePage);
      window.removeEventListener('hashchange', restorePage);
    };
  }, []);

  useEffect(() => {
    if (page.type !== 'wizard') return undefined;
    const targetId = page.focus || (page.node ? `discovered-node-${page.node}` : '');
    if (!targetId) return undefined;
    const timer = window.setTimeout(() => {
      const target = document.getElementById(targetId);
      if (!target) return;
      target.scrollIntoView({ block: 'center', behavior: 'smooth' });
      if (typeof target.focus === 'function') target.focus({ preventScroll: true });
    }, 50);
    return () => window.clearTimeout(timer);
  }, [page]);

  const openNodeReview = () => {
    navigateToPage({ type: 'wizard', strategy: page.strategy, stage: 'review' });
  };

  const openDiscoveredNodes = () => {
    navigateToPage({ type: 'wizard', strategy: page.strategy, stage: 'discovered' });
  };

  const returnToInventory = () => {
    navigateToPage({ type: 'wizard', strategy: page.strategy, stage: 'inventory' }, true);
  };

  const commitConfiguration = async () => {
    setInventoryError('');
    setInventoryStatus('Saving configuration...');
    setIsSavingConfiguration(true);
    try {
      const response = await fetch('/api/v1/configuration', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ preferences: nodeConfigs, blueprint, outputDirectory })
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `Configuration could not be saved (HTTP ${response.status}).`);
      setInventoryStatus(`Configuration saved for ${result.savedNodes} node${result.savedNodes === 1 ? '' : 's'}.`);
    } catch (error) {
      setInventoryError(error.message);
      setInventoryStatus('Configuration save failed');
    } finally {
      setIsSavingConfiguration(false);
    }
  };

  const loadInventory = useCallback(async () => {
    const response = await fetch('/api/v1/nodes');
    if (!response.ok) throw new Error(`Inventory API returned HTTP ${response.status}.`);
    const loadedNodes = (await response.json()).map(normalizeNode);
    setNodes(loadedNodes);
    setNodeConfigs((current) => Object.fromEntries(loadedNodes.map((node) => {
      const savedPreferences = Object.fromEntries(
        Object.entries(node.preferences || {}).filter(([key]) => key !== 'ansibleGroup')
      );
      if (!Array.isArray(savedPreferences.roles) && (savedPreferences.role === 'master' || savedPreferences.role === 'worker')) {
        savedPreferences.roles = [savedPreferences.role];
      }
      const currentPreferences = Object.fromEntries(
        Object.entries(current[node.uuid] || {}).filter(([key]) => key !== 'ansibleGroup')
      );
      return [node.uuid, {
        rootDisk: findFastestDrive(node.inventory.disks),
        netType: 'single',
        singleNic: defaultSingleNic(node, blueprintRef.current.genesisNic),
        singleVlanEnabled: true,
        singleVlanId: '281',
        bondNics: [],
        bondVlanEnabled: true,
        bondVlanId: '281',
        ...savedPreferences,
        ...currentPreferences,
        ansibleHost: currentPreferences.ansibleHost
          || savedPreferences.ansibleHost
          || (node.is_placeholder ? defaultAnsibleHost(node) : '')
      }];
    })));
    return loadedNodes;
  }, []);

  const refreshInventory = async () => {
    setIsRefreshingInventory(true);
    setInventoryError('');
    setInventoryStatus('Refreshing inventory...');
    try {
      const loadedNodes = await loadInventory();
      const discoveredCount = loadedNodes.filter((node) => !node.is_placeholder).length;
      setInventoryStatus(
        `Inventory refreshed: ${discoveredCount} discovered hardware node${discoveredCount === 1 ? '' : 's'}`
      );
    } catch (error) {
      setInventoryError(error.message);
      setInventoryStatus('Inventory refresh failed');
    } finally {
      setIsRefreshingInventory(false);
    }
  };

  useEffect(() => {
    let cancelled = false;
    const initialize = async () => {
      try {
        const configResponse = await fetch('/api/v1/config');
        if (!configResponse.ok) throw new Error(`Configuration API returned HTTP ${configResponse.status}.`);
        const config = await configResponse.json();
        if (cancelled) return;
        setAnsibleWorkingDir(config.ansibleWorkingDir);
        setOutputDirectory(config.outputDirectory || config.defaultOutputDirectory);
        setBlueprint(config.blueprint);
        setRedfishEndpoints((config.redfishEndpoints || []).map(({ id, name, baseUrl }) => ({
          id,
          name,
          baseUrl
        })));
        setHttpsEnabled(Boolean(config.httpsEnabled));
        setOcpInstallEnabled(config.ocpInstallEnabled === true);
        const loadedNodes = await loadInventory();
        if (!cancelled) {
          setInventoryError('');
          setInventoryStatus(
            loadedNodes.length
              ? `${loadedNodes.length} node${loadedNodes.length === 1 ? '' : 's'} loaded`
              : 'Inventory is empty; add named nodes or wait for IPA reports'
          );
        }
      } catch (error) {
        if (!cancelled) {
          setInventoryError(error.message);
          setInventoryStatus('Inventory unavailable');
        }
      }
    };
    const refresh = async () => {
      try {
        const loadedNodes = await loadInventory();
        if (!cancelled) {
          setInventoryError('');
          setInventoryStatus(
            loadedNodes.length
              ? `${loadedNodes.length} node${loadedNodes.length === 1 ? '' : 's'} loaded`
              : 'Inventory is empty; add named nodes or wait for IPA reports'
          );
        }
      } catch (error) {
        if (!cancelled) {
          setInventoryError(error.message);
          setInventoryStatus('Inventory unavailable');
        }
      }
    };
    initialize();
    const refreshTimer = window.setInterval(refresh, 15000);
    return () => {
      cancelled = true;
      window.clearInterval(refreshTimer);
    };
  }, [loadInventory]);

  const updateBlueprintField = (field, value) => {
    setBlueprint(prev => ({ ...prev, [field]: value }));
  };

  const handleAddRedfishEndpoint = () => {
    const endpointId = globalThis.crypto?.randomUUID?.() || `endpoint-${Date.now()}`;
    setRedfishEndpoints((current) => [
      ...current,
      {
        id: endpointId,
        name: '',
        baseUrl: 'https://'
      }
    ]);
  };

  const handleRedfishChange = (id, field, value) => {
    setRedfishEndpoints((current) => current.map((endpoint) => (
      endpoint.id === id ? { ...endpoint, [field]: value } : endpoint
    )));
  };

  const handleRemoveRedfishEndpoint = (id) => {
    const endpoint = redfishEndpoints.find((item) => item.id === id);
    const profileName = endpoint?.name?.trim() || 'this BMC profile';
    if (!globalThis.confirm(`Remove BMC profile "${profileName}"?`)) return;
    setRedfishEndpoints((current) => current.filter((item) => item.id !== id));
  };

  const saveRedfishEndpoints = async () => {
    const response = await fetch('/api/v1/redfish/endpoints', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpoints: redfishEndpoints })
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Could not save BMC profiles (HTTP ${response.status}).`);
    setRedfishEndpoints(result.endpoints);
  };

  const retrieveRedfishInventory = async (endpointId, username, password, allowUntrustedTls) => {
    await saveRedfishEndpoints();
    const response = await fetch('/api/v1/redfish/retrieve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ endpointId, username, password, allowUntrustedTls })
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Redfish retrieval failed (HTTP ${response.status}).`);
    await loadInventory();
    return result;
  };

  const addNamedNode = async () => {
    setInventoryError('');
    try {
      const response = await fetch('/api/v1/nodes', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ansibleHost: newNodeName })
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `Could not add node (HTTP ${response.status}).`);
      setNewNodeName('');
      await loadInventory();
      setInventoryStatus(`Named host ${result.preferences.ansibleHost} added`);
    } catch (error) {
      setInventoryError(error.message);
    }
  };

  const updateConfigField = (uuid, field, value) => {
    setNodeConfigs((prev) => {
      const next = { ...prev, [uuid]: { ...prev[uuid], [field]: value } };
      if (field === 'roles' && !(value || []).includes('master')) {
        next[uuid] = { ...next[uuid], rendezvous: false };
      }
      if (field === 'rendezvous' && value === true) {
        for (const [otherId, config] of Object.entries(next)) {
          if (otherId !== uuid) next[otherId] = { ...config, rendezvous: false };
        }
      }
      return next;
    });
  };

  const updateDiscoveryAssignment = (nodeUuid, field, value) => {
    setDiscoveryAssignments((current) => {
      const updated = { ...current };
      if (field === 'clear' || (field === 'ansibleHost' && !value.trim())) {
        delete updated[nodeUuid];
      } else {
        updated[nodeUuid] = field === 'unlink' ? { unlink: true } : { [field]: value };
      }
      return updated;
    });
  };

  const updateDiscoveredInventory = async () => {
    const assignments = Object.entries(discoveryAssignments).flatMap(([nodeUuid, assignment]) => {
      if (assignment.unlink) return [{ nodeUuid, unlink: true }];
      if (assignment.placeholderUuid) return [{ nodeUuid, placeholderUuid: assignment.placeholderUuid }];
      if (assignment.ansibleHost?.trim()) return [{ nodeUuid, ansibleHost: assignment.ansibleHost.trim() }];
      return [];
    });
    if (!assignments.length) {
      setInventoryStatus('Choose a node or inventory name to link, unlink a node, or clear an assignment.');
      return;
    }

    setInventoryError('');
    setInventoryStatus('Updating inventory assignments...');
    try {
      const response = await fetch('/api/v1/nodes/assignments', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ assignments })
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `Inventory assignments failed (HTTP ${response.status}).`);
      await loadInventory();
      setDiscoveryAssignments({});
      setInventoryStatus(`Updated links for ${result.updated} node${result.updated === 1 ? '' : 's'}.`);
    } catch (error) {
      setInventoryError(error.message);
      setInventoryStatus('Inventory update failed');
    }
  };

  const deleteInventoryNode = async (node) => {
    const nodeName = node.preferences?.ansibleHost || node.serial_number || node.uuid;
    if (!globalThis.confirm(`Delete ${node.is_placeholder ? 'inventory item' : 'discovered node'} "${nodeName}"?`)) return;
    setInventoryError('');
    try {
      const response = await fetch(`/api/v1/nodes/${encodeURIComponent(node.uuid)}`, { method: 'DELETE' });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `Could not delete node (HTTP ${response.status}).`);
      await loadInventory();
      setDiscoveryAssignments((current) => {
        const updated = { ...current };
        delete updated[node.uuid];
        for (const [discoveredUuid, assignment] of Object.entries(updated)) {
          if (assignment.placeholderUuid === node.uuid) delete updated[discoveredUuid];
        }
        return updated;
      });
      setInventoryStatus(`Deleted ${node.is_placeholder ? 'inventory item' : 'discovered node'} ${nodeName}.`);
    } catch (error) {
      setInventoryError(error.message);
      setInventoryStatus('Node deletion failed');
    }
  };

  const handleBondNicToggle = (uuid, nicName, isChecked) => {
    setNodeConfigs(prev => {
      const currentBonds = prev[uuid].bondNics || [];
      const updatedBonds = isChecked ? [...currentBonds, nicName] : currentBonds.filter(name => name !== nicName);
      return { ...prev, [uuid]: { ...prev[uuid], bondNics: updatedBonds } };
    });
  };

  const commitReviewedConfiguration = async () => {
    setInventoryError('');
    setConfigPreview(null);
    setYamlView('');
    setInventoryStatus('Committing reviewed inventory and preferences...');
    try {
      const saveResponse = await fetch('/api/v1/ansible-files', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ preferences: nodeConfigs, blueprint, outputDirectory })
      });
      if (!saveResponse.ok) {
        const error = await saveResponse.json();
        throw new Error(error.error || `Ansible files could not be committed (HTTP ${saveResponse.status}).`);
      }
      const result = await saveResponse.json();
      const installConfigFile = result.installConfigFile || '';
      const agentConfigFile = result.agentConfigFile || '';
      let statusText = `Reviewed files committed. Inventory: ${result.inventoryFile}`;
      if (installConfigFile && agentConfigFile) {
        statusText = `Reviewed files committed. Wrote ${installConfigFile} and ${agentConfigFile}.`;
      } else if (result.installFilesMessage) {
        statusText = `Reviewed files committed. Inventory: ${result.inventoryFile}. ${result.installFilesMessage}`;
      }
      setInventoryStatus(statusText);
      setConfigPreview({
        installConfig: result.installConfig || '',
        agentConfig: result.agentConfig || '',
        error: result.configPreviewError || '',
        installConfigFile,
        agentConfigFile,
        installFilesMessage: result.installFilesMessage || ''
      });
    } catch (error) {
      setInventoryError(error.message);
      setInventoryStatus('Save or export failed');
    }
  };
  const header = (
    <Masthead backgroundColor="dark">
      <MastheadMain>
        <MastheadBrand style={{ color: '#ffffff', display: 'flex', alignItems: 'center', gap: '0.625rem', textDecoration: 'none' }}>
          <RedhatIcon style={{ color: '#ffffff', fontSize: '1.6rem' }} />
          <span style={{ color: '#d2d2d2', fontWeight: '300' }}>OpenShift Bare-Metal Builder</span>
        </MastheadBrand>
      </MastheadMain>
    </Masthead>
  );

  return (
    <>
    <Page header={header} sidebar={null} className="openshift-builder-wizard" style={{ height: '100vh' }}>
      <div style={{ height: 'calc(100vh - 4.375rem)', display: 'flex', flexDirection: 'column' }}>
        {page.type === 'landing' && (
          <StrategyLandingScreen
            onStart={() => navigateToPage({ type: 'wizard', strategy: 'pxe', stage: 'blueprint' })}
            onOpenBmc={() => navigateToPage({ type: 'wizard', strategy: 'pxe', stage: 'bmc' })}
          />
        )}

        {page.type === 'wizard' && (
          <div className="workflow-layout" style={{ display: 'flex', flex: 1, minHeight: 0 }}>
            <WorkflowSidebar
              activeStage={page.stage}
              onNavigate={(stage) => navigateToPage({
                type: 'wizard',
                strategy: page.strategy,
                stage
              })}
            />
            <section aria-label="Workflow content" style={{ flex: 1, minWidth: 0, overflow: 'auto', display: 'flex', flexDirection: 'column' }}>
              {page.stage === 'blueprint' && (
                <>
                  <BlueprintStep
                    blueprint={blueprint}
                    onChangeField={updateBlueprintField}
                    onChangeListField={(field, value) => updateBlueprintField(
                      field,
                      value.split(/[\n,]/).map((entry) => entry.trim()).filter(Boolean)
                    )}
                    outputDirectory={outputDirectory}
                    onOutputDirectoryChange={setOutputDirectory}
                    ansibleWorkingDir={ansibleWorkingDir}
                    httpsEnabled={httpsEnabled}
                    onAddRegistry={() => setBlueprint((current) => ({ ...current, mirrorRegistries: [...current.mirrorRegistries, ''] }))}
                    onRegistryChange={(index, value) => setBlueprint((current) => {
                      const registries = [...current.mirrorRegistries];
                      registries[index] = value;
                      return { ...current, mirrorRegistries: registries };
                    })}
                    onRemoveRegistry={(index) => setBlueprint((current) => ({
                      ...current,
                      mirrorRegistries: current.mirrorRegistries.filter((_, itemIndex) => itemIndex !== index)
                    }))}
                  />
                  <div className="workflow-actions">
                    <div>
                      <Button variant="secondary" onClick={commitConfiguration} isDisabled={isSavingConfiguration}>
                        {isSavingConfiguration ? 'Committing...' : 'Commit Blueprint'}
                      </Button>
                      <p role={inventoryError ? 'alert' : 'status'} className="workflow-action-status">
                        {inventoryError || inventoryStatus}
                      </p>
                    </div>
                    <Button variant="primary" onClick={openDiscoveredNodes}>
                      Continue to Discovered Nodes
                    </Button>
                  </div>
                </>
              )}
              {page.stage === 'bmc' && (
                <RedfishManagementStep
                  endpoints={redfishEndpoints}
                  httpsEnabled={httpsEnabled}
                  onAddEndpoint={handleAddRedfishEndpoint}
                  onEndpointChange={handleRedfishChange}
                  onRemoveEndpoint={handleRemoveRedfishEndpoint}
                  onSaveEndpoints={saveRedfishEndpoints}
                  onRetrieve={retrieveRedfishInventory}
                  onReviewNodes={openDiscoveredNodes}
                />
              )}
              {page.stage === 'review' && (
                <InventoryReviewPage
                  nodes={nodes}
                  configs={nodeConfigs}
                  machineNetworkCidr={blueprint.machineNetworkCidr}
                  outputDirectory={outputDirectory}
                  status={inventoryStatus}
                  error={inventoryError}
                  isRefreshing={isRefreshingInventory}
                  onRefresh={refreshInventory}
                  onBack={returnToInventory}
                  onConfirm={commitReviewedConfiguration}
                  configPreview={configPreview}
                  onViewYaml={setYamlView}
                  ocpInstallEnabled={ocpInstallEnabled}
                  httpsEnabled={httpsEnabled}
                  onGoToDiscovered={(nodeUuid) => navigateToStage('discovered', nodeUuid ? { node: nodeUuid } : {})}
                  onGoToBlueprint={() => navigateToStage('blueprint', { focus: 'ansible-output-directory' })}
                  onGoToInventory={(nodeUuid) => navigateToStage('inventory', nodeUuid ? { focus: `inventory-node-${nodeUuid}` } : {})}
                />
              )}
              {page.stage === 'discovered' && (
                <DiscoveredNodesPage
                  nodes={nodes}
                  assignments={discoveryAssignments}
                  onAssignmentChange={updateDiscoveryAssignment}
                  inventoryItems={nodes.filter((node) => node.is_placeholder)}
                  onDeleteNode={deleteInventoryNode}
                  onAddInventoryItem={addNamedNode}
                  newNodeName={newNodeName}
                  onNewNodeNameChange={setNewNodeName}
                  onRefresh={refreshInventory}
                  onUpdateInventory={updateDiscoveredInventory}
                  onBack={returnToInventory}
                  isRefreshing={isRefreshingInventory}
                  status={inventoryStatus}
                  error={inventoryError}
                />
              )}
              {page.stage === 'inventory' && (
                <InventoryStep
                  nodes={nodes}
                  configs={nodeConfigs}
                  onChangeField={updateConfigField}
                  onBondToggle={handleBondNicToggle}
                  onReview={openNodeReview}
                  onCommitConfiguration={commitConfiguration}
                  isSavingConfiguration={isSavingConfiguration}
                  status={inventoryStatus}
                  error={inventoryError}
                  onGoToDiscovered={() => navigateToStage('discovered')}
                />
              )}
            </section>
          </div>
        )}

      </div>
    </Page>
    {yamlView && (
      <YamlPopout
        which={yamlView}
        installConfig={configPreview?.installConfig || ''}
        agentConfig={configPreview?.agentConfig || ''}
        written={Boolean(configPreview?.installConfigFile)}
        onChoose={setYamlView}
        onClose={() => setYamlView('')}
      />
    )}
    </>
  );
}

function WorkflowSidebar({ activeStage, onNavigate }) {
  const sections = [
    { stage: 'blueprint', label: 'Global Cluster Blueprint' },
    { stage: 'bmc', label: 'BMC / iLO Profiles' },
    { stage: 'discovered', label: 'Discovered Nodes' },
    { stage: 'inventory', label: 'Inventory Config' },
    { stage: 'review', label: 'Review' }
  ];

  return (
    <aside aria-label="Inventory workflow navigation" className="workflow-sidebar">
      <div className="workflow-sidebar-brand">
        <RedhatIcon aria-hidden="true" />
        <span>BUILDER</span>
      </div>
      <strong className="workflow-sidebar-heading">
        Workflow
      </strong>
      <nav aria-label="Workflow pages" style={{ display: 'grid', gap: '0.25rem' }}>
        {sections.map(({ stage, label }) => {
          const isActive = activeStage === stage;
          return (
            <Button
              key={stage}
              variant="link"
              className={`workflow-nav-button${isActive ? ' is-active' : ''}`}
              aria-current={isActive ? 'page' : undefined}
              onClick={() => onNavigate(stage)}
            >
              {label}
            </Button>
          );
        })}
      </nav>
    </aside>
  );
}

function StrategyLandingScreen({ onStart, onOpenBmc }) {
  return (
    <PageSection variant="default" className="splash-page">
      <div className="splash-content">
        <section className="splash-hero" aria-labelledby="splash-title">
          <div className="splash-copy">
            <div className="splash-brand">
              <RedhatIcon aria-hidden="true" />
              <span>OPENSHIFT BARE-METAL BUILDER</span>
            </div>
            <p className="splash-eyebrow">AUTOMATED HARDWARE DISCOVERY &amp; OPENSHIFT INSTALL CONFIGURATION</p>
            <Title id="splash-title" headingLevel="h1" size="4xl" className="splash-title">
              From bare metal to OpenShift-ready.
            </Title>
            <p className="splash-description">
              Discover your servers, shape the install configuration, and prepare
              Ansible inventory and variables in one streamlined workflow.
            </p>
            <div className="splash-actions">
              <Button variant="primary" onClick={onStart} icon={<AutomationIcon />}>
                Start cluster configuration
              </Button>
              <Button variant="secondary" onClick={onOpenBmc} icon={<InfrastructureIcon />}>
                Manage BMC / iLO profiles
              </Button>
            </div>
            <p className="splash-note">
              Built for disconnected environments. Your hardware data aligned with automation.
            </p>
          </div>
          <div className="splash-workflow" aria-label="Workflow overview">
            <div className="splash-workflow-heading">A clear path to deployment</div>
            <div className="splash-flow-step">
              <span className="splash-step-number">01</span>
              <span className="splash-step-icon"><AutomationIcon /></span>
              <span><strong>Discover hardware</strong><small>PXE or iLO</small></span>
            </div>
            <div className="splash-flow-connector" />
            <div className="splash-flow-step">
              <span className="splash-step-number">02</span>
              <span className="splash-step-icon"><InfrastructureIcon /></span>
              <span><strong>Configure inventory</strong><small>Match hosts, disks, and networks</small></span>
            </div>
            <div className="splash-flow-connector" />
            <div className="splash-flow-step">
              <span className="splash-step-number">03</span>
              <span className="splash-step-icon"><CheckCircleIcon /></span>
              <span><strong>Review and generate</strong><small>Export Ansible-ready files</small></span>
            </div>
          </div>
        </section>
        <div className="splash-capabilities">
          <article>
            <span className="splash-capability-icon"><AutomationIcon /></span>
            <div><strong>Flexible discovery</strong><p>Collect inventory through Ironic Python Agent or Redfish-capable BMCs.</p></div>
          </article>
          <article>
            <span className="splash-capability-icon"><NetworkIcon /></span>
            <div><strong>One shared workflow</strong><p>Bring discovered nodes together for host assignment and hardware preferences.</p></div>
          </article>
          <article>
            <span className="splash-capability-icon"><ClusterIcon /></span>
            <div><strong>Install-ready output</strong><p>Generate a clean inventory and host/group variables for your Ansible environment.</p></div>
          </article>
        </div>
        <footer className="splash-footer">
          <span>Designed for OpenShift bare-metal installation automation</span>
        </footer>
      </div>
    </PageSection>
  );
}
function InstallSecrets({ outputDirectory, httpsEnabled }) {
  const fileInputRef = useRef(null);
  const emptySecretStatus = {
    pullSecretStored: false,
    pullSecretBuiltIn: false,
    pullSecretReady: false,
    vaultPasswordAvailable: false,
    privateKeyStored: false,
    sshPublicKey: ''
  };
  const [status, setStatus] = useState(emptySecretStatus);
  const [pullSecretText, setPullSecretText] = useState('');
  const [publicKeyText, setPublicKeyText] = useState('');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const canSave = Boolean(outputDirectory) && httpsEnabled && !busy;

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      if (!outputDirectory) {
        setStatus(emptySecretStatus);
        return;
      }
      try {
        const response = await fetch(
          `/api/v1/install-secrets?outputDirectory=${encodeURIComponent(outputDirectory)}`
        );
        const result = await response.json();
        if (!response.ok) {
          throw new Error(result.error || `Could not read install secret status (HTTP ${response.status}).`);
        }
        if (!cancelled) {
          setStatus({
            pullSecretStored: Boolean(result.pullSecretStored),
            pullSecretBuiltIn: Boolean(result.pullSecretBuiltIn),
            pullSecretReady: Boolean(result.pullSecretReady),
            vaultPasswordAvailable: Boolean(result.vaultPasswordAvailable),
            privateKeyStored: Boolean(result.privateKeyStored),
            sshPublicKey: typeof result.sshPublicKey === 'string' ? result.sshPublicKey : ''
          });
        }
      } catch (loadError) {
        if (!cancelled) setError(loadError.message);
      }
    };
    load();
    return () => {
      cancelled = true;
    };
  }, [outputDirectory]);

  const applyStatus = (result) => {
    setStatus({
      pullSecretStored: Boolean(result.pullSecretStored),
      pullSecretBuiltIn: Boolean(result.pullSecretBuiltIn),
      pullSecretReady: Boolean(result.pullSecretReady),
      vaultPasswordAvailable: Boolean(result.vaultPasswordAvailable),
      privateKeyStored: Boolean(result.privateKeyStored),
      sshPublicKey: typeof result.sshPublicKey === 'string' ? result.sshPublicKey : ''
    });
  };

  const postSecret = async (path, body) => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const response = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `Request failed (HTTP ${response.status}).`);
      applyStatus(result);
      return result;
    } catch (postError) {
      setError(postError.message);
      return null;
    } finally {
      setBusy(false);
    }
  };

  const onPullSecretFile = (event) => {
    const file = event.target.files && event.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      setPullSecretText(typeof reader.result === 'string' ? reader.result : '');
      setError('');
      setMessage('Pull secret file loaded. Save it to keep it for this workspace.');
    };
    reader.onerror = () => setError('Could not read that file.');
    reader.readAsText(file);
  };

  const savePullSecret = async () => {
    const text = pullSecretText.trim();
    if (!text) {
      setError(status.pullSecretBuiltIn
        ? 'Paste a pull secret to replace the one in the vault. Leave it blank and skip Save to keep that one.'
        : 'Paste the cluster pull secret, or choose the pull-secret.json file you downloaded.');
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      setError('The pull secret must be the JSON you downloaded, with an auths object.');
      return;
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) || !parsed.auths || typeof parsed.auths !== 'object' || Array.isArray(parsed.auths)) {
      setError('The pull secret must be JSON with an auths object.');
      return;
    }
    if (!Object.keys(parsed.auths).length) {
      setError('The pull secret needs at least one registry under auths.');
      return;
    }
    const saved = await postSecret('/api/v1/install-secrets/pull-secret', {
      outputDirectory,
      pullSecret: text
    });
    if (!saved) return;
    setPullSecretText('');
    if (fileInputRef.current) fileInputRef.current.value = '';
    setMessage('Pull secret saved in the Ansible vault for this workspace. It is not in the inventory or the database.');
  };

  const createSshKey = async () => {
    if (status.privateKeyStored && !window.confirm('Create a new SSH key? The previous private key will no longer be offered for download.')) {
      return;
    }
    const saved = await postSecret('/api/v1/install-secrets/ssh-key', {
      outputDirectory,
      replace: Boolean(status.privateKeyStored)
    });
    if (!saved) return;
    setMessage('SSH key created. Download the private key and keep it. The public key is shown here.');
  };

  const usePublicKey = async () => {
    const text = publicKeyText.trim();
    if (!text) {
      setError('Paste one public key line.');
      return;
    }
    if (text.includes('PRIVATE KEY') || text.includes('-----BEGIN')) {
      setError('That looks like a private key. Paste the public key, one line that starts with ssh-ed25519, ssh-rsa, or ecdsa-sha2-nistp256.');
      return;
    }
    const lines = text.split(/\r?\n/).filter(Boolean);
    if (lines.length !== 1) {
      setError('Paste one public key line that starts with ssh-ed25519, ssh-rsa, or ecdsa-sha2-nistp256.');
      return;
    }
    let replace = false;
    if (status.privateKeyStored && status.sshPublicKey !== text) {
      if (!window.confirm('Use this public key instead? The stored private key will be removed because it will no longer match.')) return;
      replace = true;
    }
    const saved = await postSecret('/api/v1/install-secrets/ssh-public-key', {
      outputDirectory,
      sshPublicKey: text,
      replace
    });
    if (!saved) return;
    setPublicKeyText('');
    setMessage(replace
      ? 'Public key saved. The previous private key was removed.'
      : 'Public key saved for this cluster.');
  };

  const downloadPrivateKey = async () => {
    setBusy(true);
    setError('');
    setMessage('');
    try {
      const response = await fetch(
        `/api/v1/install-secrets/ssh-private-key?outputDirectory=${encodeURIComponent(outputDirectory)}`
      );
      if (!response.ok) {
        const result = await response.json().catch(() => ({}));
        throw new Error(result.error || `Could not download the private key (HTTP ${response.status}).`);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'id_ed25519';
      link.click();
      URL.revokeObjectURL(url);
      setMessage('Private key download started. Keep that file. This page does not show the private key.');
    } catch (downloadError) {
      setError(downloadError.message);
    } finally {
      setBusy(false);
    }
  };

  const pullSecretReady = Boolean(status.pullSecretReady);
  const sshReady = Boolean(status.sshPublicKey);

  return (
    <div className="install-secrets">
      <FormGroup
        label="Cluster pull secret"
        fieldId="bp-pull-secret"
        labelHelp={<FieldHelp header="Cluster pull secret" body="The OpenShift installer uses this JSON file to download cluster images. Paste the contents or choose the pull-secret.json file from your Red Hat account." />}
      >
        <div className="secret-status-row">
          <Label status={pullSecretReady ? 'success' : 'warning'}>
            {pullSecretReady ? 'Ready' : 'Missing'}
          </Label>
        </div>
        <TextArea
          id="bp-pull-secret"
          style={{ resize: 'vertical', minHeight: '5rem', fontFamily: 'monospace', fontSize: '0.85rem' }}
          value={pullSecretText}
          onChange={(_event, value) => setPullSecretText(value)}
          placeholder='{"auths":{"registry.example.com":{"auth":"..."}}}'
          spellCheck={false}
          autoComplete="off"
        />
        <HelperText>
          <HelperTextItem>
            {status.pullSecretBuiltIn
              ? 'This container was built with a pull secret in the Ansible vault. Paste or choose a file to store a different one for this workspace. Leave the box blank to keep the one that was built in.'
              : 'Paste the cluster pull secret, or choose the pull-secret.json file you downloaded. A saved copy is stored in the Ansible vault.'}
          </HelperTextItem>
        </HelperText>
        <div className="install-secret-actions">
          <input
            id="bp-pull-secret-file"
            ref={fileInputRef}
            type="file"
            accept="application/json,.json"
            aria-label="Choose pull-secret.json"
            onChange={onPullSecretFile}
            hidden
          />
          <Button
            className="file-upload-trigger"
            variant="secondary"
            onClick={() => fileInputRef.current?.click()}
          >
            Choose pull-secret.json
          </Button>
          <Button id="bp-pull-secret-save" variant="secondary" onClick={savePullSecret} isDisabled={!canSave}>
            Save pull secret
          </Button>
        </div>
        <HelperText>
          <HelperTextItem>
            {status.pullSecretReady && status.pullSecretStored
              ? 'A pull secret saved for this workspace replaces the one built into the container.'
              : status.pullSecretReady
                ? 'Using the pull secret from the Ansible vault in this container. Paste one here to replace it for this workspace.'
                : (status.pullSecretBuiltIn || status.pullSecretStored) && !status.vaultPasswordAvailable
                  ? 'The pull secret is in the Ansible vault. The vault password file is not available.'
                  : (status.pullSecretBuiltIn || status.pullSecretStored)
                    ? 'The vault password did not open the pull secret.'
                    : 'No pull secret is available yet. Paste one to store it in the vault for this workspace.'}
            {' '}A saved pull secret is written as cluster-install/pull-secret.vault, outside the generated inventory.
          </HelperTextItem>
        </HelperText>
      </FormGroup>
      <FormGroup
        label="SSH key for the cluster nodes"
        fieldId="bp-ssh-public-key"
        labelHelp={<FieldHelp header="SSH key" body="The installer places this public key on every node so you can log in after the cluster is installed. Keep the private key somewhere safe." />}
      >
        <div className="secret-status-row">
          <Label status={sshReady ? 'success' : 'warning'}>
            {sshReady ? 'Ready' : 'Missing'}
          </Label>
        </div>
        <HelperText>
          <HelperTextItem>
            Create a key if you do not already have one. You can also paste a public key. The install uses the public key. Download the private key and keep it somewhere else.
          </HelperTextItem>
        </HelperText>
        {status.sshPublicKey && (
          <TextArea
            id="bp-ssh-public-key-stored"
            className="install-secret-key"
            value={status.sshPublicKey}
            readOnly
            aria-label="Public key for this cluster"
            rows={3}
            spellCheck={false}
          />
        )}
        <div className="install-secret-actions">
          <Button id="bp-ssh-create" variant="secondary" onClick={createSshKey} isDisabled={!canSave}>
            Create an SSH key
          </Button>
          <Button id="bp-ssh-download" variant="secondary" onClick={downloadPrivateKey} isDisabled={!canSave || !status.privateKeyStored}>
            Download private key
          </Button>
        </div>
        {!status.privateKeyStored && status.sshPublicKey && (
          <HelperText>
            <HelperTextItem>No private key is stored here. Keep the private half wherever you created this public key.</HelperTextItem>
          </HelperText>
        )}
        <TextArea
          id="bp-ssh-public-key"
          style={{ resize: 'vertical', minHeight: '3.75rem', fontFamily: 'monospace', fontSize: '0.85rem' }}
          value={publicKeyText}
          onChange={(_event, value) => setPublicKeyText(value)}
          placeholder="ssh-ed25519 AAAA... comment"
          spellCheck={false}
          autoComplete="off"
          aria-label="Paste an existing public key"
        />
        <div className="install-secret-actions">
          <Button id="bp-ssh-public-key-save" variant="secondary" onClick={usePublicKey} isDisabled={!canSave}>
            Use this public key
          </Button>
        </div>
      </FormGroup>
      {!httpsEnabled && (
        <p role="status">Open this page over HTTPS before saving a pull secret or SSH key.</p>
      )}
      {!outputDirectory && (
        <p role="status">Choose the workspace directory before saving a pull secret or SSH key.</p>
      )}
      {(error || message) && (
        <p id="bp-install-secret-status" role={error ? 'alert' : 'status'}>{error || message}</p>
      )}
    </div>
  );
}

function BlueprintStep({ blueprint, onChangeField, onChangeListField, onAddRegistry, onRegistryChange, onRemoveRegistry, outputDirectory, onOutputDirectoryChange, ansibleWorkingDir, httpsEnabled }) {
  const [advancedOpen, setAdvancedOpen] = useSessionFlag('bp-advanced-open', false);

  return (
    <PageSection variant="default" className="workflow-page">
      <div className="workflow-page-content">
      <div className="pf-v6-u-mb-md">
        <div className="workflow-page-header">
          <div>
            <span className="workflow-eyebrow">CLUSTER FOUNDATION</span>
            <Title headingLevel="h1" size="2xl" className="pf-v6-u-mb-xs"><ClusterIcon className="pf-v6-u-mr-sm page-title-icon" /> Global Cluster Blueprint</Title>
            <p>Set the shared identity, topology, network, and workspace settings for this installation.</p>
          </div>
        </div>
      </div>
      <Gallery hasGutter minWidths={{ default: 'min(100%, 26.875rem)' }}>
        <GalleryItem>
          <Card isPlain className="openshift-node-card" style={{ height: '100%' }}>
            <CardHeader>
              <CardTitle helpHeader="Identity and topology" helpBody="These names become the cluster DNS names. Compact uses three combined control-plane and worker nodes. Highly Available uses separate control-plane nodes. Single node uses one machine.">
                Identity & Topology
              </CardTitle>
            </CardHeader>
            <CardBody>
              <FormGroup label="Cluster Name" isRequired fieldId="bp-cluster-name"><TextInput id="bp-cluster-name" value={blueprint.clusterName} onChange={(_e, val) => onChangeField('clusterName', val)} /></FormGroup>
              <FormGroup label="Base Domain" isRequired fieldId="bp-base-domain" className="pf-v6-u-mt-md"><TextInput id="bp-base-domain" value={blueprint.baseDomain} onChange={(_e, val) => onChangeField('baseDomain', val)} placeholder="ocp.internal" /></FormGroup>
              <FormGroup label="Topology" className="pf-v6-u-mt-md">
                <div className="choice-row">
                  <Radio id="topo-compact" name="t-g" label="Compact" isChecked={blueprint.controlPlaneTopology === 'Compact'} onChange={() => onChangeField('controlPlaneTopology', 'Compact')} />
                  <Radio id="topo-ha" name="t-g" label="Highly Available" isChecked={blueprint.controlPlaneTopology === 'HighlyAvailable'} onChange={() => onChangeField('controlPlaneTopology', 'HighlyAvailable')} />
                  <Radio id="topo-sno" name="t-g" label="Single node" isChecked={blueprint.controlPlaneTopology === 'SingleNode'} onChange={() => onChangeField('controlPlaneTopology', 'SingleNode')} />
                </div>
                <HelperText><HelperTextItem>Compact is three nodes, and each node is a master, a worker, and storage. Larger clusters can mix those roles.</HelperTextItem></HelperText>
              </FormGroup>
            </CardBody>
          </Card>
        </GalleryItem>
        <GalleryItem>
          <Card isPlain className="openshift-node-card" style={{ height: '100%' }}>
            <CardHeader>
              <CardTitle helpHeader="Cluster network" helpBody="These addresses live on the machine network. The gateway is the default route. The API and ingress VIPs are unused addresses that the cluster shares.">
                Cluster Network
              </CardTitle>
            </CardHeader>
            <CardBody>
              <FormGroup
                label="Machine network CIDR"
                fieldId="bp-machine-network-cidr"
                labelHelp={<FieldHelp header="Machine network CIDR" body="The subnet where the OpenShift hosts are connected, for example 192.0.2.0/24. Every node address, the gateway, and the VIPs must sit in this range." />}
              >
                <TextInput
                  id="bp-machine-network-cidr"
                  value={blueprint.machineNetworkCidr || ''}
                  onChange={(_event, value) => onChangeField('machineNetworkCidr', value)}
                  placeholder="192.0.2.0/24"
                />
              </FormGroup>
              <FormGroup
                label="Network gateway"
                fieldId="bp-network-gateway"
                className="pf-v6-u-mt-md"
                labelHelp={<FieldHelp header="Network gateway" body="The default router for the machine network. The DHCP address pool is configured elsewhere and is not stored on this page." />}
              >
                <TextInput id="bp-network-gateway" value={blueprint.networkGateway || ''} onChange={(_event, value) => onChangeField('networkGateway', value)} placeholder="192.0.2.1" />
                <HelperText><HelperTextItem>Default router for hosts on the machine network. The DHCP pool is not stored here.</HelperTextItem></HelperText>
              </FormGroup>
              <FormGroup
                label="API VIP"
                fieldId="bp-api-vip"
                className="pf-v6-u-mt-md"
                labelHelp={<FieldHelp header="API VIP" body="A spare machine-network address used by the Kubernetes API. Compact and Highly Available clusters need this address. A single-node cluster can leave it blank." />}
              >
                <TextInput id="bp-api-vip" value={blueprint.apiVip || ''} onChange={(_event, value) => onChangeField('apiVip', value)} placeholder="192.0.2.2" />
                <HelperText><HelperTextItem>Shared API address on the machine network. Compact and Highly Available need this address. Single node leaves it blank.</HelperTextItem></HelperText>
              </FormGroup>
              <FormGroup
                label="Ingress VIP"
                fieldId="bp-ingress-vip"
                className="pf-v6-u-mt-md"
                labelHelp={<FieldHelp header="Ingress VIP" body="A spare machine-network address used by application routes. Use a different address from the API VIP and from every node." />}
              >
                <TextInput id="bp-ingress-vip" value={blueprint.ingressVip || ''} onChange={(_event, value) => onChangeField('ingressVip', value)} placeholder="192.0.2.3" />
                <HelperText><HelperTextItem>Shared application address on the machine network. Use a different address from the API VIP and from every node.</HelperTextItem></HelperText>
              </FormGroup>
            </CardBody>
          </Card>
        </GalleryItem>
        <GalleryItem>
          <Card isPlain className="openshift-node-card" style={{ height: '100%' }}>
            <CardHeader>
              <CardTitle helpHeader="Ansible workspace" helpBody="Generated inventory and variable files are written under this directory. The path must stay inside the mounted workspace.">
                Ansible Workspace
              </CardTitle>
            </CardHeader>
            <CardBody>
              <p>Choose where generated inventory and variable files will be written. The selected directory must be inside the mounted workspace.</p>
              <FormGroup label="Workspace directory" isRequired fieldId="ansible-output-directory">
                <TextInput
                  id="ansible-output-directory"
                  value={outputDirectory}
                  onChange={(_event, value) => onOutputDirectoryChange(value)}
                />
                <HelperText>
                  <HelperTextItem>
                    Allowed workspace: {ansibleWorkingDir || 'the mounted Ansible workspace'}.
                    Files are written in an ocp-metal-ui subdirectory.
                  </HelperTextItem>
                </HelperText>
              </FormGroup>
            </CardBody>
          </Card>
        </GalleryItem>
      </Gallery>
      <Card isPlain className="openshift-node-card pf-v6-u-mt-md">
        <CardHeader>
          <CardTitle helpHeader="Advanced cluster settings" helpBody="DNS, time servers, disconnected registry mirrors, and extra CA certificates. Leave these collapsed unless this environment needs them.">
            Advanced
          </CardTitle>
        </CardHeader>
        <CardBody>
          <ExpandableSection
            toggleText={advancedOpen ? 'Hide advanced settings' : 'Show DNS, NTP, mirrors, and CA trust'}
            isExpanded={advancedOpen}
            onToggle={(_event, expanded) => setAdvancedOpen(expanded)}
          >
            <FormGroup label="DNS servers" fieldId="bp-dns-servers">
              <TextArea
                id="bp-dns-servers"
                value={(blueprint.dnsServers || []).join('\n')}
                onChange={(_event, value) => onChangeListField('dnsServers', value)}
                placeholder={'192.0.2.35'}
                rows={3}
              />
              <HelperText><HelperTextItem>Enter one IP address or hostname per line.</HelperTextItem></HelperText>
            </FormGroup>
            <FormGroup label="NTP sources" fieldId="bp-ntp-servers" className="pf-v6-u-mt-md">
              <TextArea
                id="bp-ntp-servers"
                value={(blueprint.ntpServers || []).join('\n')}
                onChange={(_event, value) => onChangeListField('ntpServers', value)}
                placeholder={'time1.example.com\ntime2.example.com'}
                rows={3}
              />
              <HelperText><HelperTextItem>Enter one server IP address or hostname per line.</HelperTextItem></HelperText>
            </FormGroup>
            <FormGroup label="Air-gapped mirror registries" fieldId="bp-mirrors" className="pf-v6-u-mt-md">
              {blueprint.mirrorRegistries.map((registry, index) => (
                <div key={index} className="blueprint-registry-row">
                  <TextInput
                    id={`bp-mirror-${index}`}
                    placeholder="registry.example.com:5000"
                    value={registry}
                    onChange={(_event, value) => onRegistryChange(index, value)}
                  />
                  <Button variant="secondary" onClick={() => onRemoveRegistry(index)}>Remove</Button>
                </div>
              ))}
              <Button variant="secondary" onClick={onAddRegistry} className="pf-v6-u-mt-xs">
                <AddCircleOIcon /> Add mirror source
              </Button>
            </FormGroup>
            <FormGroup label="Additional trust bundle (root CA certificate PEM)" fieldId="bp-ca-certs" className="pf-v6-u-mt-md">
              <TextArea style={{ resize: 'vertical', minHeight: '5rem', fontFamily: 'monospace', fontSize: '0.85rem' }} id="bp-ca-certs" value={blueprint.caCertBundle} onChange={(_e, val) => onChangeField('caCertBundle', val)} placeholder="-----BEGIN CERTIFICATE-----\nMIID5TCCAs2gAwIBAgIJAK...\n-----END CERTIFICATE-----" />
            </FormGroup>
          </ExpandableSection>
        </CardBody>
      </Card>
      <Card isPlain className="openshift-node-card pf-v6-u-mt-md">
        <CardHeader>
          <CardTitle helpHeader="Install secrets" helpBody="The pull secret and SSH key stay in the workspace vault. They are not written to inventory files or the database.">
            <KeyIcon className="pf-v6-u-mr-xs page-title-icon" /> Install secrets
          </CardTitle>
        </CardHeader>
        <CardBody>
          <InstallSecrets outputDirectory={outputDirectory} httpsEnabled={httpsEnabled} />
          <p>BMC passwords are entered only when inventory is retrieved, and they are not stored. The pull secret and the SSH key are not written to inventory, group_vars, host_vars, or the database.</p>
        </CardBody>
      </Card>
      </div>
    </PageSection>
  );
}

function RedfishManagementStep({
  endpoints,
  httpsEnabled,
  onAddEndpoint,
  onEndpointChange,
  onRemoveEndpoint,
  onSaveEndpoints,
  onRetrieve,
  onReviewNodes
}) {
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');

  const saveEndpoints = async () => {
    setError('');
    setStatus('');
    try {
      await onSaveEndpoints();
      setStatus('BMC profiles saved.');
    } catch (saveError) {
      setError(saveError.message);
    }
  };

  return (
    <PageSection variant="default" className="workflow-page">
      <div className="workflow-page-content">
        <div className="workflow-page-header">
          <div>
            <span className="workflow-eyebrow">OUT-OF-BAND DISCOVERY</span>
            <Title headingLevel="h1" size="2xl">BMC / iLO Profiles</Title>
            <p>Retrieve server inventory securely when PXE or IPA discovery is unavailable.</p>
          </div>
          <Button variant="secondary" onClick={onAddEndpoint} icon={<AddCircleOIcon />}>Add BMC profile</Button>
        </div>
      <Card isPlain className="openshift-node-card">
        <CardHeader style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <Title headingLevel="h2" size="lg">Redfish endpoints</Title>
        </CardHeader>
        <CardBody>
          <p>Use this workflow when PXE/IPA is unavailable. Profiles contain only a name and BMC URL. Retrieved hardware joins the shared discovered-node workflow for inventory assignment and hardware configuration. Credentials are requested only for retrieval and are never saved.</p>
          {!httpsEnabled && (
            <p role="alert" style={{ color: '#a30000', fontWeight: 600 }}>
              HTTPS is not configured. BMC retrieval is disabled because credentials must not be sent over HTTP.
            </p>
          )}
          {(error || status) && <p role={error ? 'alert' : 'status'} className={`workflow-status${error ? ' is-error' : ''}`}>{error || status}</p>}
          {!endpoints.length && (
            <div className="bmc-empty-state">
              <InfrastructureIcon aria-hidden="true" />
              <strong>No BMC profiles yet</strong>
              <span>Add a Redfish HTTPS endpoint to retrieve hardware inventory from a server.</span>
            </div>
          )}
          {endpoints.map((endpoint, index) => (
            <RedfishEndpointCard
              key={endpoint.id}
              endpoint={endpoint}
              index={index}
              httpsEnabled={httpsEnabled}
              onChange={onEndpointChange}
              onRemove={onRemoveEndpoint}
              onRetrieve={onRetrieve}
            />
          ))}
          <div className="bmc-actions">
            <Button variant="secondary" onClick={saveEndpoints} isDisabled={endpoints.length === 0}>Save BMC profiles</Button>
            <Button variant="primary" onClick={onReviewNodes}>Continue to Discovered Nodes</Button>
          </div>
        </CardBody>
      </Card>
      </div>
    </PageSection>
  );
}

function RedfishEndpointCard({ endpoint, index, httpsEnabled, onChange, onRemove, onRetrieve }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [allowUntrustedTls, setAllowUntrustedTls] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const [busy, setBusy] = useState(false);

  const retrieve = async () => {
    setError('');
    setStatus('');
    setBusy(true);
    try {
      const result = await onRetrieve(endpoint.id, username, password, allowUntrustedTls);
      const warnings = result.warnings || [];
      setStatus(
        `Retrieved ${result.serial_number || result.uuid}${warnings.length ? `. Warnings: ${warnings.join(' ')}` : '.'}`
      );
    } catch (retrieveError) {
      setError(retrieveError.message);
    } finally {
      setPassword('');
      setUsername('');
      setBusy(false);
    }
  };

  return (
    <Card isPlain className="openshift-node-card" style={{ marginTop: '1rem' }}>
      <CardHeader>
        <Title headingLevel="h4" size="md">BMC profile {index + 1}{endpoint.name ? `: ${endpoint.name}` : ''}</Title>
      </CardHeader>
      <CardBody>
        <Gallery hasGutter minWidths={{ default: '13.75rem' }}>
          <GalleryItem><FormGroup label="Profile name" isRequired fieldId={`redfish-name-${endpoint.id}`}><TextInput id={`redfish-name-${endpoint.id}`} value={endpoint.name} onChange={(_event, value) => onChange(endpoint.id, 'name', value)} /></FormGroup></GalleryItem>
          <GalleryItem>
            <FormGroup label="Redfish HTTPS URL" isRequired fieldId={`redfish-url-${endpoint.id}`}>
              <TextInput id={`redfish-url-${endpoint.id}`} value={endpoint.baseUrl} onChange={(_event, value) => onChange(endpoint.id, 'baseUrl', value)} />
              <HelperText><HelperTextItem>For example: https://192.0.2.20</HelperTextItem></HelperText>
            </FormGroup>
          </GalleryItem>
        </Gallery>
        <Gallery hasGutter minWidths={{ default: '13.75rem' }} style={{ marginTop: '1rem' }}>
          <GalleryItem><FormGroup label="BMC username" isRequired fieldId={`redfish-user-${endpoint.id}`}><TextInput id={`redfish-user-${endpoint.id}`} autoComplete="off" value={username} onChange={(_event, value) => setUsername(value)} /></FormGroup></GalleryItem>
          <GalleryItem><FormGroup label="BMC password" isRequired fieldId={`redfish-password-${endpoint.id}`}><TextInput id={`redfish-password-${endpoint.id}`} type="password" autoComplete="new-password" value={password} onChange={(_event, value) => setPassword(value)} /></FormGroup></GalleryItem>
        </Gallery>
        <Checkbox
          id={`redfish-untrusted-${endpoint.id}`}
          label="Accept the risk and proceed if the BMC TLS certificate is untrusted"
          isChecked={allowUntrustedTls}
          onChange={(_event, checked) => setAllowUntrustedTls(checked)}
          className="pf-v6-u-mt-md"
        />
        <div style={{ display: 'flex', gap: '0.75rem', alignItems: 'center', marginTop: '0.75rem', flexWrap: 'wrap' }}>
          <Button variant="secondary" onClick={retrieve} isDisabled={!httpsEnabled || busy || !username || !password}>
            {busy ? 'Retrieving inventory...' : 'Retrieve Redfish inventory'}
          </Button>
          <span role={error ? 'alert' : 'status'} style={{ color: error ? '#a30000' : '#4f5255' }}>{error || status}</span>
        </div>
        <div className="bmc-profile-actions">
          <Button
            variant="secondary"
            aria-label={`Remove BMC profile ${endpoint.name || index + 1}`}
            onClick={() => onRemove(endpoint.id)}
            icon={<TrashIcon />}
          >
            Remove
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}
function DiscoveredNodesPage({ nodes, assignments, onAssignmentChange, inventoryItems, onDeleteNode, onAddInventoryItem, newNodeName, onNewNodeNameChange, onRefresh, onUpdateInventory, onBack, isRefreshing, status, error }) {
  const discoveredNodes = nodes.filter((node) => !node.is_placeholder);
  const unlinkedInventoryItems = inventoryItems;
  const selectedInventoryItems = Object.entries(assignments)
    .filter(([, assignment]) => assignment.placeholderUuid)
    .map(([nodeUuid, assignment]) => ({ nodeUuid, uuid: assignment.placeholderUuid }));
  const changedAssignments = Object.entries(assignments).flatMap(([nodeUuid, assignment]) => {
    if (assignment.unlink) return [{ nodeUuid, unlink: true }];
    if (assignment.placeholderUuid) return [{ nodeUuid, placeholderUuid: assignment.placeholderUuid }];
    if (assignment.ansibleHost?.trim()) return [{ nodeUuid, ansibleHost: assignment.ansibleHost.trim() }];
    return [];
  });
  const updatedNodeUuids = new Set(changedAssignments.map(({ nodeUuid }) => nodeUuid));
  const consumedPlaceholderUuids = new Set(
    changedAssignments.flatMap(({ placeholderUuid }) => placeholderUuid ? [placeholderUuid] : [])
  );
  const occupiedHosts = nodes
    .filter((node) => !updatedNodeUuids.has(node.uuid) && !consumedPlaceholderUuids.has(node.uuid))
    .map((node) => node.preferences?.ansibleHost)
    .filter(Boolean);
  const draftHosts = changedAssignments.flatMap((assignment) => {
    if (assignment.ansibleHost) return [assignment.ansibleHost];
    if (!assignment.placeholderUuid) return [];
    const item = inventoryItems.find(({ uuid }) => uuid === assignment.placeholderUuid);
    return item?.preferences?.ansibleHost ? [item.preferences.ansibleHost] : [];
  });
  const hasDuplicateDraftHosts = draftHosts.some(
    (host, index) => occupiedHosts.includes(host) || draftHosts.indexOf(host) !== index
  );
  const unlinkedNodeCount = discoveredNodes.filter((node) => {
    const assignment = assignments[node.uuid];
    return assignment ? Boolean(assignment.unlink) : !node.preferences?.ansibleHost;
  }).length;

  return (
    <PageSection variant="default" className="workflow-page">
      <div className="workflow-page-content discovered-page-content">
        <div className="workflow-page-header discovered-page-header">
          <div>
            <span className="workflow-eyebrow">HARDWARE DISCOVERY</span>
            <Title headingLevel="h1" size="2xl">Discovered Nodes</Title>
            <p>Link discovered hardware to inventory names, unlink existing matches, or remove mistaken discoveries.</p>
          </div>
          <div className="discovery-summary">
            <strong aria-live="polite">{discoveredNodes.length} discovered</strong>
            <span>{unlinkedNodeCount} unlinked</span>
            <span>{unlinkedInventoryItems.length} inventory names available</span>
            <Button variant="secondary" onClick={onRefresh} isDisabled={isRefreshing}>
              {isRefreshing ? 'Refreshing...' : 'Refresh inventory'}
            </Button>
          </div>
        </div>

        <div className="add-inventory-row">
          <FormGroup label="Add an inventory name" fieldId="new-ansible-host" isRequired style={{ flex: 1 }}>
            <TextInput id="new-ansible-host" value={newNodeName} onChange={(_event, value) => onNewNodeNameChange(value)} placeholder="control-01" />
          </FormGroup>
          <Button variant="secondary" onClick={onAddInventoryItem} isDisabled={!newNodeName.trim()} icon={<AddCircleOIcon />}>
            Add inventory name
          </Button>
        </div>

        {(error || status) && <p role={error ? 'alert' : 'status'} className={`workflow-status${error ? ' is-error' : ''}`}>{error || status}</p>}
        {hasDuplicateDraftHosts && (
          <p role="alert" className="workflow-status is-error">
            Each inventory name can be assigned only once. Resolve the duplicate selections before saving.
          </p>
        )}

        {discoveredNodes.length || unlinkedInventoryItems.length ? (
          <div className="discovery-table-wrap">
            <table className="workflow-discovery-table">
              <thead>
                <tr>
                  <th>Node or inventory name</th>
                  <th>Link</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {discoveredNodes.map((node) => {
                  const currentHost = node.preferences?.ansibleHost;
                  const assignment = assignments[node.uuid] || {};
                  const hasDraft = Boolean(assignments[node.uuid]);
                  return (
                    <tr key={node.uuid} id={`discovered-node-${node.uuid}`} tabIndex={-1}>
                      <td>
                        <strong>{node.serial_number || 'Serial unavailable'}</strong>
                        {node.source === 'redfish' && <div>{node.bmc_address || 'BMC address unavailable'}</div>}
                        <small style={{ color: '#6a6e73', display: 'block' }}>{node.source === 'redfish' ? 'Redfish' : 'IPA'} · UUID {node.uuid}</small>
                      </td>
                      <td className="assignment-cell">
                        {currentHost && !hasDraft ? (
                          <div className="node-link-state">
                            <strong>Linked as {currentHost}</strong>
                            <Button variant="secondary" onClick={() => onAssignmentChange(node.uuid, 'unlink')}>Unlink</Button>
                          </div>
                        ) : (
                          <div className="node-link-controls">
                            <FormGroup label="Select available inventory name" fieldId={`assignment-${node.uuid}`}>
                              <FormSelect
                                id={`assignment-${node.uuid}`}
                                value={assignment.placeholderUuid || ''}
                                onChange={(_event, value) => value
                                  ? onAssignmentChange(node.uuid, 'placeholderUuid', value)
                                  : onAssignmentChange(node.uuid, 'clear')}
                              >
                                <FormSelectOption value="" label="-- Select an inventory item --" />
                                {inventoryItems.map((item) => {
                                  const selectedByOtherNode = selectedInventoryItems.some(
                                    (selected) => selected.uuid === item.uuid && selected.nodeUuid !== node.uuid
                                  );
                                  return (
                                    <FormSelectOption
                                      key={item.uuid}
                                      value={item.uuid}
                                      label={item.preferences.ansibleHost}
                                      isDisabled={selectedByOtherNode}
                                    />
                                  );
                                })}
                              </FormSelect>
                            </FormGroup>
                            <FormGroup label="Or enter a new inventory name" fieldId={`new-host-${node.uuid}`}>
                              <TextInput
                                id={`new-host-${node.uuid}`}
                                value={assignment.ansibleHost || ''}
                                onChange={(_event, value) => onAssignmentChange(node.uuid, 'ansibleHost', value)}
                                placeholder="worker-01"
                              />
                            </FormGroup>
                            {assignment.unlink && (
                              <Button variant="secondary" onClick={() => onAssignmentChange(node.uuid, 'clear')}>
                                Keep linked as {currentHost}
                              </Button>
                            )}
                            {(assignment.placeholderUuid || assignment.ansibleHost) && (
                              <Button variant="link" onClick={() => onAssignmentChange(node.uuid, 'clear')}>
                                Clear draft link
                              </Button>
                            )}
                          </div>
                        )}
                      </td>
                      <td className="node-action-cell">
                        <div className="row-danger-actions">
                          <Button
                            variant="secondary"
                            aria-label={`Delete discovered node ${node.serial_number || node.uuid}`}
                            onClick={() => onDeleteNode(node)}
                            icon={<TrashIcon />}
                          >
                            Delete
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
                {unlinkedInventoryItems.map((item) => {
                  const linkedNode = selectedInventoryItems.find(({ uuid }) => uuid === item.uuid);
                  const availableNodes = discoveredNodes.filter((node) => {
                    const nodeAssignment = assignments[node.uuid];
                    if (node.uuid === linkedNode?.nodeUuid) return true;
                    if (nodeAssignment && !nodeAssignment.unlink) return false;
                    return !node.preferences?.ansibleHost || Boolean(nodeAssignment?.unlink);
                  });
                  return (
                    <tr key={item.uuid} id={`discovered-node-${item.uuid}`} tabIndex={-1}>
                      <td>
                        <strong>{item.preferences?.ansibleHost}</strong>
                        <div>Inventory name · awaiting discovered hardware</div>
                      </td>
                      <td className="assignment-cell">
                        <FormGroup label="Select an available discovered node" fieldId={`inventory-link-${item.uuid}`}>
                          <FormSelect
                            id={`inventory-link-${item.uuid}`}
                            value={linkedNode?.nodeUuid || ''}
                            onChange={(_event, value) => {
                              if (linkedNode && linkedNode.nodeUuid !== value) {
                                onAssignmentChange(linkedNode.nodeUuid, 'clear');
                              }
                              if (value) onAssignmentChange(value, 'placeholderUuid', item.uuid);
                            }}
                          >
                            <FormSelectOption value="" label="-- Select a discovered node --" />
                            {availableNodes.map((node) => (
                              <FormSelectOption
                                key={node.uuid}
                                value={node.uuid}
                                label={`${node.serial_number || node.uuid} · ${node.source === 'redfish' ? 'Redfish' : 'IPA'}`}
                              />
                            ))}
                          </FormSelect>
                        </FormGroup>
                      </td>
                      <td className="node-action-cell">
                        <div className="row-danger-actions">
                          <Button
                            variant="secondary"
                            aria-label={`Delete inventory name ${item.preferences?.ansibleHost}`}
                            onClick={() => onDeleteNode(item)}
                            icon={<TrashIcon />}
                          >
                            Delete
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="empty-workflow-state">
            <strong>No discovered nodes or inventory names yet</strong>
            <span>Refresh after IPA reports arrive, or add an inventory name above.</span>
            <div className="empty-workflow-actions">
              <Button variant="primary" onClick={onRefresh} isDisabled={isRefreshing}>
                {isRefreshing ? 'Refreshing...' : 'Refresh inventory'}
              </Button>
            </div>
          </div>
        )}

        <div className="workflow-actions pf-v6-u-mt-xl">
          <Button variant="secondary" onClick={onBack}>Back to inventory configuration</Button>
          <Button variant="primary" onClick={onUpdateInventory} isDisabled={!changedAssignments.length || hasDuplicateDraftHosts || isRefreshing}>
            Save links
          </Button>
        </div>
      </div>
    </PageSection>
  );
}

function InventoryNodeCard({ node, cfg, onChangeField, onBondToggle }) {
  const [hardwareOpen, setHardwareOpen] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useSessionFlag(`inv-advanced-open-${node.uuid}`, cfg.netType === 'bond');
  const hasHardware = true;
  const selectedHardware = node;

  return (
    <Card isPlain className="openshift-node-card" id={`inventory-node-${node.uuid}`} tabIndex={-1}>
      <CardHeader style={{ paddingBottom: '0.5rem' }}>
        <div>
          <Title headingLevel="h3" size="lg" style={{ color: '#151515' }}>
            <strong>
              Node Host: {selectedHardware.serial_number || 'Serial unavailable'} ({cfg.ansibleHost || 'Unnamed host'})
            </strong>
          </Title>
          <small style={{ color: '#6a6e73', fontFamily: 'monospace' }}>UUID: {selectedHardware.uuid}</small>
        </div>
        <Label status="success" icon={<CheckCircleIcon />}>
          IPA/Redfish Inventory Received
        </Label>
      </CardHeader>
      <CardBody style={{ paddingTop: '0.5rem' }}>
        <div className="hardware-profile">
          <ExpandableSection
            toggleText={hardwareSummary(selectedHardware.inventory)}
            isExpanded={hardwareOpen}
            onToggle={(_event, expanded) => setHardwareOpen(expanded)}
          >
            <div>{selectedHardware.inventory.cpus.count} cores ({selectedHardware.inventory.cpus.model})</div>
            <div>{Math.round(selectedHardware.inventory.memory.total / 1073741824)} GB RAM</div>
            <div className="node-device-lists">
              <div>
                <strong>Storage devices ({(selectedHardware.inventory.disks || []).length})</strong>
                <div className="node-device-list">
                  {(selectedHardware.inventory.disks || []).length === 0 && <div>No storage devices reported</div>}
                  {(selectedHardware.inventory.disks || []).map((disk) => (
                    <div key={disk.serial}>{disk.model} — {disk.name || disk.serial} ({Math.round(disk.size / 1000000000)} GB)</div>
                  ))}
                </div>
              </div>
              <div>
                <strong>NICs ({(selectedHardware.inventory.interfaces || []).length})</strong>
                <div className="node-device-list">
                  {(selectedHardware.inventory.interfaces || []).length === 0 && <div>No NICs reported</div>}
                  {(selectedHardware.inventory.interfaces || []).map((nic) => (
                    <div key={nic.name}>{nic.name} [{nic.mac}]</div>
                  ))}
                </div>
              </div>
            </div>
          </ExpandableSection>
        </div>
        <FormGroup label="Install disk" isRequired fieldId={`disk-${node.uuid}`} className="pf-v6-u-mb-md">
          <FormSelect id={`disk-${node.uuid}`} value={cfg.rootDisk || ''} onChange={(_e, val) => onChangeField(node.uuid, 'rootDisk', val)} isDisabled={!hasHardware}>
            <FormSelectOption value="" label="-- Choose target drive --" isDisabled />
            {(selectedHardware?.inventory.disks || []).map(d => {
              const speedTag = d.model.toLowerCase().includes('nvme') ? ' [Fastest: NVMe]' : d.model.toLowerCase().includes('ssd') ? ' [Fast: SSD]' : '';
              return <FormSelectOption key={d.serial} value={d.serial} label={`${d.model}${speedTag} (${Math.round(d.size / 1000000000)} GB)`} />;
            })}
          </FormSelect>
          <HelperText><HelperTextItem>OpenShift installs on this disk. The other reported drives stay in the host inventory.</HelperTextItem></HelperText>
        </FormGroup>
        <Title headingLevel="h4" size="md" className="pf-v6-u-mb-xs" style={{ display: 'flex', alignItems: 'center', color: '#151515' }}><NetworkIcon className="pf-v6-u-mr-xs" style={{ color: '#4f5255' }} /> Machine network</Title>
        <div className="choice-row pf-v6-u-mb-sm">
          <Radio id={`net-single-${node.uuid}`} name={`net-${node.uuid}`} label="Standalone NIC" isChecked={cfg.netType === 'single'} onChange={() => onChangeField(node.uuid, 'netType', 'single')} isDisabled={!hasHardware} />
          <Radio
            id={`net-bond-${node.uuid}`}
            name={`net-${node.uuid}`}
            label="Aggregated Bond"
            isChecked={cfg.netType === 'bond'}
            onChange={() => {
              onChangeField(node.uuid, 'netType', 'bond');
              setAdvancedOpen(true);
            }}
            isDisabled={!hasHardware}
          />
        </div>
        {cfg.netType === 'single' && (
          <div className="nic-mode-panel">
            <FormGroup label="Machine-network NIC" isRequired fieldId={`s-nic-${node.uuid}`} className="pf-v6-u-mb-sm">
              <FormSelect
                id={`s-nic-${node.uuid}`}
                value={cfg.singleNic || ''}
                onChange={(_event, value) => onChangeField(node.uuid, 'singleNic', value)}
                isDisabled={!hasHardware}
              >
                <FormSelectOption value="" label="-- Choose port --" isDisabled />
                {(selectedHardware?.inventory.interfaces || []).map((nic) => {
                  const linkIndicator = nic.linkStatus === 'up'
                    ? 'Connected'
                    : nic.linkStatus === 'down'
                      ? 'Disconnected'
                      : 'Unknown';
                  return (
                    <FormSelectOption
                      key={nic.name}
                      value={nic.name}
                      label={`${linkIndicator} — ${nic.name} [${nic.mac}]`}
                    />
                  );
                })}
              </FormSelect>
              <HelperText><HelperTextItem>The other reported NICs stay in the host inventory.</HelperTextItem></HelperText>
            </FormGroup>
          </div>
        )}
        <FormGroup label="Roles" fieldId={`role-${node.uuid}`} className="pf-v6-u-mt-md">
          <div className="choice-row">
            {NODE_ROLES.map((role) => (
              <Checkbox
                key={role}
                id={`role-${role}-${node.uuid}`}
                label={ROLE_LABELS[role]}
                isChecked={selectedRoles(cfg).includes(role)}
                onChange={(_event, checked) => {
                  const nextRoles = NODE_ROLES.filter((name) => (name === role ? checked : selectedRoles(cfg).includes(name)));
                  onChangeField(node.uuid, 'roles', nextRoles);
                }}
                isDisabled={!hasHardware}
              />
            ))}
          </div>
          <HelperText><HelperTextItem>Compact uses master, worker, and storage on every node. When master is selected with other duties, the installer treats the node as a master.</HelperTextItem></HelperText>
        </FormGroup>
        <ExpandableSection
          className="pf-v6-u-mt-md"
          toggleText={advancedOpen ? 'Hide advanced network and addressing' : 'Show bond members, VLAN, rendezvous, and last octet'}
          isExpanded={advancedOpen}
          onToggle={(_event, expanded) => setAdvancedOpen(expanded)}
        >
          {cfg.netType === 'bond' && (
            <div className="nic-mode-panel">
              <div className="card-title-row">
                <strong>Bond members</strong>
                <FieldHelp header="Bond members" body="A bond joins two or more NICs into one machine-network link. Check every port that should carry cluster traffic." />
              </div>
              <div style={{ display: 'grid', gap: '0.25rem' }}>
                {(selectedHardware?.inventory.interfaces || []).map((nic) => (
                  <div key={nic.name} className="bond-member-row">
                    <Checkbox
                      label={(
                        <span>
                          <NicLinkIndicator status={nic.linkStatus} />
                          {nic.name} [{nic.mac}] — {nic.linkStatus === 'up' ? 'Connected' : nic.linkStatus === 'down' ? 'Disconnected' : 'Unknown'}
                        </span>
                      )}
                      id={`b-n-${node.uuid}-${nic.name}`}
                      isChecked={(cfg.bondNics || []).includes(nic.name)}
                      onChange={(_e, checked) => onBondToggle(node.uuid, nic.name, checked)}
                      isDisabled={!hasHardware}
                    />
                  </div>
                ))}
              </div>
              <HelperText><HelperTextItem>Checked NICs form the machine-network bond. Unchecked NICs stay in the host inventory.</HelperTextItem></HelperText>
            </div>
          )}
          {cfg.netType === 'single' && (
            <div className="choice-row pf-v6-u-mt-sm">
              <Checkbox
                label="Enable VLAN encapsulation"
                id={`v-s-${node.uuid}`}
                isChecked={cfg.singleVlanEnabled || false}
                onChange={(_e, chk) => onChangeField(node.uuid, 'singleVlanEnabled', chk)}
                isDisabled={!hasHardware}
              />
              <FieldHelp header="VLAN" body="A VLAN tags machine-network traffic so it can share a physical switch port with other networks. Enter the VLAN ID used on this cluster." />
              {cfg.singleVlanEnabled && (
                <TextInput
                  className="vlan-id-input"
                  type="number"
                  placeholder="VLAN ID"
                  aria-label="VLAN ID"
                  value={cfg.singleVlanId || ''}
                  onChange={(_e, val) => onChangeField(node.uuid, 'singleVlanId', val)}
                />
              )}
            </div>
          )}
          {cfg.netType === 'bond' && (
            <div className="choice-row pf-v6-u-mt-sm">
              <Checkbox
                label="Attach VLAN to bond0"
                id={`v-b-${node.uuid}`}
                isChecked={cfg.bondVlanEnabled || false}
                onChange={(_e, chk) => onChangeField(node.uuid, 'bondVlanEnabled', chk)}
                isDisabled={!hasHardware}
              />
              <FieldHelp header="VLAN" body="A VLAN tags machine-network traffic on the bond. Enter the VLAN ID used on this cluster." />
              {cfg.bondVlanEnabled && (
                <TextInput
                  className="vlan-id-input"
                  type="number"
                  placeholder="VLAN ID"
                  aria-label="VLAN ID"
                  value={cfg.bondVlanId || ''}
                  onChange={(_e, val) => onChangeField(node.uuid, 'bondVlanId', val)}
                />
              )}
            </div>
          )}
          <div className="choice-row pf-v6-u-mt-sm">
            <Checkbox
              label="Rendezvous host"
              id={`rendezvous-${node.uuid}`}
              isChecked={cfg.rendezvous === true}
              onChange={(_event, checked) => onChangeField(node.uuid, 'rendezvous', checked)}
              isDisabled={!hasHardware || !selectedRoles(cfg).includes('master')}
            />
            <FieldHelp header="Rendezvous host" body="One master holds the rendezvous address that the other nodes contact during install. Only a master can be the rendezvous host." />
          </div>
          <HelperText><HelperTextItem>One master holds the rendezvous IP that the other nodes contact during install.</HelperTextItem></HelperText>
          <FormGroup
            label="Last octet"
            fieldId={`octet-${node.uuid}`}
            className="pf-v6-u-mt-md"
            labelHelp={<FieldHelp header="Last octet" body="The last number of this node's machine-network address. Combined with the machine network CIDR. Leave blank to keep the address reported by IPA." />}
          >
            <TextInput
              id={`octet-${node.uuid}`}
              value={cfg.ipv4LastOctet || ''}
              onChange={(_event, value) => onChangeField(node.uuid, 'ipv4LastOctet', value)}
              placeholder="15"
              isDisabled={!hasHardware}
            />
            <HelperText>
              <HelperTextItem>Combined with the machine network to set this node's address. Leave blank to keep the IPA address.</HelperTextItem>
            </HelperText>
          </FormGroup>
        </ExpandableSection>
      </CardBody>
    </Card>
  );
}

function InventoryStep({ nodes, configs, onChangeField, onBondToggle, onReview, onCommitConfiguration, isSavingConfiguration, status, error, onGoToDiscovered }) {
  const inventoryNodes = nodes.filter((node) => !node.is_placeholder && node.preferences?.ansibleHost);

  return (
    <PageSection variant="default" className="workflow-page">
      <div className="pf-v6-u-mb-md">
        <div className="workflow-page-header">
          <div>
            <span className="workflow-eyebrow">NODE PREFERENCES</span>
            <Title headingLevel="h1" size="2xl" className="pf-v6-u-mb-xs"><InfrastructureIcon className="pf-v6-u-mr-sm page-title-icon" /> Inventory Configuration</Title>
            <p>Choose installation disks, network interfaces, and roles for each assigned node.</p>
          </div>
        </div>
        {(error || status) && <p role={error ? 'alert' : 'status'} className={`workflow-status${error ? ' is-error' : ''}`}>{error || status}</p>}
      </div>
      {inventoryNodes.length === 0 && !error && (
        <div className="empty-workflow-state">
          <strong>No assigned inventory nodes yet</strong>
          <span>Link discovered hardware to inventory names, then return here to choose disks and networks.</span>
          <div className="empty-workflow-actions">
            <Button variant="primary" onClick={onGoToDiscovered}>Go to Discovered Nodes</Button>
          </div>
        </div>
      )}
      <Gallery hasGutter minWidths={{ default: 'min(100%, 42.5rem)' }}>
        {inventoryNodes.map((node) => (
          <GalleryItem key={node.uuid}>
            <InventoryNodeCard
              node={node}
              cfg={configs[node.uuid] || {}}
              onChangeField={onChangeField}
              onBondToggle={onBondToggle}
            />
          </GalleryItem>
        ))}
      </Gallery>
      <div className="workflow-actions">
        <div>
          <Button variant="secondary" onClick={onCommitConfiguration} isDisabled={isSavingConfiguration}>
            {isSavingConfiguration ? 'Committing...' : 'Commit Configuration'}
          </Button>
          <p role={error ? 'alert' : 'status'} className="workflow-action-status">{error || status}</p>
        </div>
        <Button variant="primary" onClick={onReview}>
          Continue to Review
        </Button>
      </div>
    </PageSection>
  );
}

function InventoryReviewPage({ nodes, configs, machineNetworkCidr, outputDirectory, status, error, isRefreshing, onRefresh, onBack, onConfirm, configPreview, onViewYaml, ocpInstallEnabled, httpsEnabled, onGoToDiscovered, onGoToBlueprint, onGoToInventory }) {
  const discoveredNodes = nodes.filter((node) => !node.is_placeholder);
  const unnamedNodes = nodes.filter((node) => !configs[node.uuid]?.ansibleHost?.trim());
  const missingSerials = discoveredNodes.filter((node) => !node.serial_number);
  const isCommitting = status.startsWith('Committing');
  const canConfirm = nodes.length > 0
    && Boolean(outputDirectory)
    && unnamedNodes.length === 0
    && missingSerials.length === 0
    && !isCommitting;

  return (
    <PageSection variant="default" className="workflow-page">
      <div className="workflow-page-content">
        <div className="workflow-page-header">
          <div>
            <span className="workflow-eyebrow">FINAL CHECK</span>
            <Title headingLevel="h1" size="2xl">Review and confirm</Title>
            <p>Check host names and hardware identifiers before generating Ansible files.</p>
          </div>
        </div>
        <div role={error ? 'alert' : 'status'} className="pf-v6-u-mt-md" style={{ color: error ? '#a30000' : '#4f5255' }}>
          {error || status}
        </div>
        <Card isPlain className="openshift-node-card pf-v6-u-mt-md">
          <CardHeader>
            <Title headingLevel="h2" size="lg">Inventory summary</Title>
          </CardHeader>
          <CardBody>
            <p><strong>{nodes.length}</strong> total nodes: <strong>{discoveredNodes.length}</strong> discovered, <strong>{nodes.length - discoveredNodes.length}</strong> named and awaiting hardware.</p>
            <div className="output-path-row">
              <p><strong>Destination:</strong> {outputDirectory ? `${outputDirectory}/ocp-metal-ui/` : 'Not configured'}</p>
              {outputDirectory ? <CopyButton text={`${outputDirectory}/ocp-metal-ui/`} /> : (
                <Button variant="link" onClick={onGoToBlueprint}>Set workspace directory</Button>
              )}
            </div>
            {!outputDirectory && (
              <div className="review-blocker" role="alert">
                <span>Destination is not configured.</span>
                <Button variant="secondary" onClick={onGoToBlueprint}>Go to Blueprint workspace directory</Button>
              </div>
            )}
            {unnamedNodes.length > 0 && (
              <div className="review-blocker" role="alert">
                <span>{unnamedNodes.length} node(s) need a host name before continuing.</span>
                <Button variant="secondary" onClick={() => onGoToDiscovered(unnamedNodes[0].uuid)}>
                  Assign host names on Discovered Nodes
                </Button>
              </div>
            )}
            {missingSerials.length > 0 && (
              <div className="review-blocker" role="alert">
                <span>{missingSerials.length} discovered node(s) have no serial number; export will be rejected until each serial is reported.</span>
                <Button variant="secondary" onClick={() => onGoToDiscovered(missingSerials[0].uuid)}>
                  Review nodes missing a serial
                </Button>
              </div>
            )}
          </CardBody>
        </Card>
        {nodes.length > 0 ? (
          <Card isPlain className="openshift-node-card pf-v6-u-mt-md">
            <CardHeader>
              <Title headingLevel="h2" size="lg">Node roster</Title>
              <Button variant="secondary" onClick={onRefresh} isDisabled={isRefreshing}>
                {isRefreshing ? 'Refreshing...' : 'Refresh inventory'}
              </Button>
            </CardHeader>
            <CardBody>
              <div role="list" aria-label="All nodes in inventory" className="review-roster">
                {nodes.map((node) => {
                  const config = configs[node.uuid] || {};
                  const statusText = node.is_placeholder
                    ? 'Named host · waiting for hardware'
                    : `${node.source === 'redfish' ? 'Redfish' : 'IPA'} · discovered`;
                  const address = hostAddress(
                    config.ipv4LastOctet,
                    machineNetworkCidr,
                    node.inventory?.current_ip
                  );
                  const vlan = assignedVlan(config);
                  return (
                    <div key={node.uuid} role="listitem" className="review-roster-item" id={`review-node-${node.uuid}`}>
                      <div>
                        <strong>Host name</strong><br />
                        {config.ansibleHost || (
                          <Button variant="link" onClick={() => onGoToDiscovered(node.uuid)}>Assign a host name</Button>
                        )}
                      </div>
                      <div><strong>Roles</strong><br />{roleLabel(config)}</div>
                      <div><strong>Rendezvous</strong><br />{config.rendezvous ? 'Yes' : 'No'}</div>
                      <div><strong>Storage devices</strong><br />{(node.inventory?.disks || []).length}</div>
                      <div><strong>NICs</strong><br />{(node.inventory?.interfaces || []).length}</div>
                      <div>
                        <strong>Install disk</strong><br />
                        {config.rootDisk || (
                          node.is_placeholder
                            ? 'Not chosen'
                            : <Button variant="link" onClick={() => onGoToInventory(node.uuid)}>Choose install disk</Button>
                        )}
                      </div>
                      <div>
                        <strong>Machine NIC</strong><br />
                        {config.netType === 'bond'
                          ? ((config.bondNics || []).join(', ') || (
                            node.is_placeholder
                              ? 'Bond not chosen'
                              : <Button variant="link" onClick={() => onGoToInventory(node.uuid)}>Choose bond members</Button>
                          ))
                          : (config.singleNic || (
                            node.is_placeholder
                              ? 'Not chosen'
                              : <Button variant="link" onClick={() => onGoToInventory(node.uuid)}>Choose machine NIC</Button>
                          ))}
                      </div>
                      <div><strong>Address</strong><br />{address}</div>
                      {vlan && (
                        <div><strong>VLAN</strong><br />{vlan}</div>
                      )}
                      <div>
                        <strong>Serial number</strong><br />
                        {node.serial_number || (node.is_placeholder
                          ? 'Awaiting discovery'
                          : <Button variant="link" onClick={() => onGoToDiscovered(node.uuid)}>Serial not reported</Button>)}
                      </div>
                      {node.source === 'redfish' && (
                        <div><strong>BMC address</strong><br />{node.bmc_address || 'Not reported'}</div>
                      )}
                      <div><strong>Status</strong><br />{statusText}</div>
                    </div>
                  );
                })}
              </div>
            </CardBody>
          </Card>
        ) : (
          <div className="empty-workflow-state pf-v6-u-mt-md">
            <strong>No nodes are currently in the inventory</strong>
            <span>Add a named host or wait for discovery, then refresh inventory.</span>
            <div className="empty-workflow-actions">
              <Button variant="primary" onClick={() => onGoToDiscovered()}>Go to Discovered Nodes</Button>
              <Button variant="secondary" onClick={onRefresh} isDisabled={isRefreshing}>
                {isRefreshing ? 'Refreshing...' : 'Refresh inventory'}
              </Button>
            </div>
          </div>
        )}
        <div className="yaml-review-note">
          {configPreview?.installConfigFile ? (
            <div className="output-path-row">
              <span>Wrote {configPreview.installConfigFile} and {configPreview.agentConfigFile}.</span>
              <CopyButton text={`${configPreview.installConfigFile}\n${configPreview.agentConfigFile}`} label="Copy paths" />
            </div>
          ) : (
            <p>
              {configPreview?.installFilesMessage
                || 'Generate writes the inventory under ocp-metal-ui. The pull secret in the Ansible vault, plus an SSH public key, also writes install-config.yaml and agent-config.yaml in cluster-install.'}
            </p>
          )}
        </div>
        <div className="workflow-actions pf-v6-u-pt-lg">
          <Button variant="secondary" onClick={onBack}>Back to inventory</Button>
          <div className="yaml-review-actions">
            <Button variant="secondary" onClick={() => onViewYaml('install')} isDisabled={!configPreview?.installConfig}>
              View install-config
            </Button>
            <Button variant="secondary" onClick={() => onViewYaml('agent')} isDisabled={!configPreview?.agentConfig}>
              View agent-config
            </Button>
          </div>
          <Button variant="primary" onClick={onConfirm} isDisabled={!canConfirm} >
            {isCommitting ? 'Generating...' : 'Generate Ansible Files'}
          </Button>
        </div>
        {configPreview?.error && <p role="alert" className="yaml-review-error">{configPreview.error}</p>}
        {ocpInstallEnabled && (
          <InstallClusterPanel
            httpsEnabled={httpsEnabled}
            generatedAt={configPreview?.installConfigFile ? configPreview : null}
          />
        )}
      </div>
    </PageSection>
  );
}

const OCP_INSTALL_POLL_MS = 5000;
const OCP_INSTALL_ACTIVE = new Set(['waiting', 'runner-silent', 'running']);
const OCP_INSTALL_LABELS = {
  none: 'No install has been requested.',
  waiting: 'Waiting for the edge host runner to pick up the request.',
  'runner-silent': 'The edge host runner has not answered.',
  running: 'The install play is running on the edge host.',
  succeeded: 'The install play finished.',
  failed: 'The install play failed.',
  rejected: 'The edge host runner rejected the request.',
  unknown: 'No record of this install request was found.'
};

async function fetchInstallState() {
  const response = await fetch('/api/v1/ocp-install');
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || `Install status returned HTTP ${response.status}.`);
  return body;
}

// Shown only when the UI service sets OCP_INSTALL_ENABLED=1. The button
// writes a request file after the server re-checks the generated files.
// The root runner on the edge host runs the install play and writes the
// status and log this panel polls. The UI never runs the install.
// Sent on the install POST and DELETE. The server refuses them without it,
// which stops another web page from starting an install (CSRF).
const OCP_INSTALL_HEADERS = { 'X-Requested-With': 'ocp-metal-ui' };

function InstallClusterPanel({ httpsEnabled, generatedAt }) {
  const [state, setState] = useState(null);
  const [error, setError] = useState('');
  const [loadError, setLoadError] = useState('');
  const [busy, setBusy] = useState(false);

  const [tick, setTick] = useState(0);
  const refresh = useCallback(() => setTick((value) => value + 1), []);

  useEffect(() => {
    let cancelled = false;
    fetchInstallState()
      .then((body) => {
        if (!cancelled) {
          setState(body);
          setLoadError('');
        }
      })
      .catch((fetchError) => {
        if (!cancelled) setLoadError(fetchError.message);
      });
    return () => {
      cancelled = true;
    };
  }, [tick, generatedAt]);

  const runState = state?.status?.state || 'none';
  const active = OCP_INSTALL_ACTIVE.has(runState);
  useEffect(() => {
    if (!active) return undefined;
    const timer = setInterval(refresh, OCP_INSTALL_POLL_MS);
    return () => clearInterval(timer);
  }, [active, refresh]);

  if (!state && loadError) {
    return (
      <Card isPlain className="pf-v6-u-mt-lg" aria-label="Install the cluster">
        <CardBody><p role="alert" className="yaml-review-error">{loadError}</p></CardBody>
      </Card>
    );
  }
  if (!state) return null;
  if (state.enabled === false) {
    return (
      <Card isPlain className="pf-v6-u-mt-lg" aria-label="Install the cluster">
        <CardBody><p>The OpenShift install button is off on this host.</p></CardBody>
      </Card>
    );
  }

  const start = async () => {
    if (!window.confirm('Start the OpenShift cluster install on the edge host with the generated files?')) return;
    setBusy(true);
    setError('');
    try {
      const response = await fetch('/api/v1/ocp-install', { method: 'POST', headers: OCP_INSTALL_HEADERS });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || `Install request failed (HTTP ${response.status}).`);
      refresh();
    } catch (postError) {
      setError(postError.message);
    } finally {
      setBusy(false);
    }
  };

  const cancel = async () => {
    const requestId = state?.status?.requestId;
    if (!requestId) return;
    setBusy(true);
    setError('');
    try {
      const response = await fetch(`/api/v1/ocp-install?requestId=${encodeURIComponent(requestId)}`, {
        method: 'DELETE',
        headers: OCP_INSTALL_HEADERS,
      });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(body.error || `Withdraw failed (HTTP ${response.status}).`);
      }
      refresh();
    } catch (deleteError) {
      setError(deleteError.message);
      refresh();
    } finally {
      setBusy(false);
    }
  };

  const status = state.status || {};
  const canStart = state.ready && httpsEnabled && !state.busy && !busy;
  let hint = '';
  if (!httpsEnabled) hint = 'Cluster installs are started only over HTTPS.';
  else if (!state.ready) hint = state.readyMessage || 'Generate the Ansible files first.';
  else if (state.busy) hint = state.busy;

  return (
    <Card isPlain className="pf-v6-u-mt-lg" aria-label="Install the cluster">
      <CardHeader><Title headingLevel="h3">Install the cluster</Title></CardHeader>
      <CardBody>
        <p>
          The edge host runs the install play with the files above. The shared edge password stays on the
          host; nothing secret is sent from this page.
        </p>
        <div className="workflow-actions pf-v6-u-pt-md">
          <Button variant="primary" onClick={start} isDisabled={!canStart}>
            {busy ? 'Requesting...' : 'Install cluster'}
          </Button>
          {(runState === 'waiting' || runState === 'runner-silent') && (
            <Button variant="secondary" onClick={cancel} isDisabled={busy}>Withdraw request</Button>
          )}
        </div>
        {hint && <p className="workflow-action-status">{hint}</p>}
        {(error || loadError) && <p role="alert" className="yaml-review-error">{error || loadError}</p>}
        {status.unlockCommand && (
          <div role="alert" className="yaml-review-error" data-install-locked={status.code}>
            <p>
              The shared edge password is locked on the edge host. Unlock it there, as root,
              on a terminal. The command asks for the password twice and keeps it in memory
              for 15 minutes. Nothing is typed into this page.
            </p>
            <div className="output-path-row">
              <pre>{status.unlockCommand}</pre>
              <CopyButton text={status.unlockCommand} />
            </div>
            <p>Then press Install cluster again.</p>
          </div>
        )}
        <p role="status" className="workflow-action-status" data-install-state={runState}>
          <strong>{OCP_INSTALL_LABELS[runState] || runState}</strong>
          {status.message ? ` ${status.message}` : ''}
          {status.exit_code !== undefined && status.exit_code !== null ? ` Exit code ${status.exit_code}.` : ''}
        </p>
        {status.logTail ? (
          <pre className="yaml-preview" aria-label="Install log" style={{ maxHeight: '24rem', overflow: 'auto' }}>
            {status.logTail}
          </pre>
        ) : null}
        {status.logPath && (
          <div className="output-path-row">
            <p className="workflow-action-status">Full log: {status.logPath} in the Ansible workspace.</p>
            <CopyButton text={status.logPath} />
          </div>
        )}
      </CardBody>
    </Card>
  );
}

function renderYaml(text) {
  const lines = highlightYamlTokens(text);
  return lines.map((tokens, lineIndex) => (
    <span key={lineIndex}>
      {tokens.map((part, partIndex) => (
        part.kind
          ? <span key={partIndex} className={`yaml-token-${part.kind}`}>{part.text}</span>
          : part.text
      ))}
      {lineIndex < lines.length - 1 ? '\n' : null}
    </span>
  ));
}

function YamlPopout({ which, installConfig, agentConfig, written, onChoose, onClose }) {
  const panelRef = useRef(null);
  useEffect(() => {
    panelRef.current?.focus();
    const onKey = (event) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);
  const title = which === 'agent' ? 'agent-config.yaml' : 'install-config.yaml';
  const text = which === 'agent' ? agentConfig : installConfig;
  return (
    <div className="yaml-popout" role="presentation" onClick={onClose}>
      <div
        className="yaml-popout-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="yaml-popout-title"
        tabIndex={-1}
        ref={panelRef}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="yaml-popout-toolbar">
          <strong id="yaml-popout-title">{title}</strong>
          <div className="yaml-popout-choice">
            <Button variant={which === 'install' ? 'primary' : 'secondary'} onClick={() => onChoose('install')}>
              install-config.yaml
            </Button>
            <Button variant={which === 'agent' ? 'primary' : 'secondary'} onClick={() => onChoose('agent')}>
              agent-config.yaml
            </Button>
          </div>
          <CopyButton text={text} />
          <Button variant="secondary" onClick={onClose}>Close</Button>
        </div>
        {which === 'install' && (
          <p className="yaml-popout-note">
            {written
              ? 'This is the install-config.yaml written in cluster-install. The agent-config.yaml beside it is the matching file.'
              : 'The pull secret stays in the Ansible vault. Save an SSH public key, and paste a pull secret if this container was not built with one, then generate again.'}
          </p>
        )}
        {which === 'agent' && written && (
          <p className="yaml-popout-note">This is the agent-config.yaml written in cluster-install.</p>
        )}
        <pre className="yaml-popout-body">{renderYaml(text)}</pre>
      </div>
    </div>
  );
}
