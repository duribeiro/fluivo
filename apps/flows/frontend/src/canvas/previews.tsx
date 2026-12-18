/**
 * The compact summary on each node card.
 *
 * A registry keyed by node type, not a switch: a type this bundle predates
 * falls through to `DefaultPreview`, which derives something informative from
 * the schema alone. That is what lets a node type registered in a later layer
 * be genuinely usable on the canvas with no code here.
 */
import type { ReactNode } from "react";

import { configSchema } from "../schema/artifact";
import { ENUM_LABELS, labelFor, variantLabel } from "../inspector/copy";
import { deref, isTaggedUnion, typesOf } from "../schema/resolve";
import type { JsonSchema, Picklists } from "../schema/types";

export interface PreviewProps {
  config: unknown;
  picklists: Picklists;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function list(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.filter(isRecord) : [];
}

function truncate(text: string, length = 90): string {
  return text.length > length ? `${text.slice(0, length)}…` : text;
}

function Pills({ items, quick = false }: { items: string[]; quick?: boolean }) {
  if (items.length === 0) {
    return null;
  }
  const shown = items.slice(0, 3);
  return (
    <div className="flex flex-wrap gap-1 mt-1">
      {shown.map((label, index) => (
        <span key={index} className={quick ? "fb-pill fb-pill-quick" : "fb-pill"}>
          {label || "Sem título"}
        </span>
      ))}
      {items.length > shown.length ? <span className="fb-pill">+{items.length - shown.length}</span> : null}
    </div>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return <span className="fb-empty">{children}</span>;
}

function SendMessagePreview({ config }: PreviewProps) {
  const blocks = list(isRecord(config) ? config["blocks"] : undefined);
  const first = blocks[0];
  const text = blocks.find((block) => block["type"] === "text");

  return (
    <>
      {text && typeof text["text"] === "string" ? (
        <p>{truncate(text["text"])}</p>
      ) : first ? (
        <Empty>
          {variantLabel(String(first["type"] ?? "bloco"))}
          {blocks.length > 1 ? ` +${blocks.length - 1}` : ""}
        </Empty>
      ) : (
        <Empty>Sem mensagens para enviar</Empty>
      )}
      <Pills items={list(isRecord(config) ? config["buttons"] : undefined).map((b) => String(b["label"] ?? ""))} />
      <Pills
        quick
        items={list(isRecord(config) ? config["quick_replies"] : undefined).map((q) => String(q["label"] ?? ""))}
      />
    </>
  );
}

/**
 * How to word one operator on a card.
 *
 * Only the symbols, which do not read as words. Everything else is derived from
 * the operator itself — `has_not` reads "has not", `not_in` reads "not in" —
 * so an operator apps/contacts/conditions.py adds later renders sensibly
 * without an entry here. The schema decides which operators exist; this only
 * decides how one looks.
 */
const OPERATOR_SYMBOLS: Record<string, string> = {
  "!=": "\u2260",
  ">=": "\u2265",
  "<=": "\u2264",
};

export function operatorCopy(op: unknown): string {
  const key = String(op ?? "");
  return OPERATOR_SYMBOLS[key] ?? ENUM_LABELS[key] ?? key.replace(/_/g, " ");
}

function ConditionPreview({ config, picklists }: PreviewProps) {
  const rules = list(isRecord(config) ? config["rules"] : undefined);
  const match = isRecord(config) && config["match"] === "any" ? "Qualquer uma" : "Todas";
  if (rules.length === 0) {
    return <Empty>Sem condições para verificar</Empty>;
  }
  return (
    <>
      <p className="font-medium">{match}</p>
      <ul>
        {rules.slice(0, 2).map((rule, index) => {
          const source = String(rule["source"] ?? "");
          const key = String(rule["key"] || source || "?");
          const options = {
            custom_field: picklists.custom_fields,
            tag: picklists.tags,
            sequence: picklists.sequences,
          }[source as "custom_field" | "tag" | "sequence"];
          const label = options?.find((option) => option.id === key)?.label ?? key;
          return (
            <li key={index}>
              {label} {operatorCopy(rule["op"])}{" "}
              {rule["value"] === undefined ? "" : String(rule["value"])}
            </li>
          );
        })}
      </ul>
      {rules.length > 2 ? <Empty>+{rules.length - 2} a mais</Empty> : null}
    </>
  );
}

function RandomizerPreview({ config }: PreviewProps) {
  const paths = list(isRecord(config) ? config["paths"] : undefined);
  const total = paths.reduce((sum, path) => sum + (typeof path["weight"] === "number" ? path["weight"] : 0), 0);
  if (paths.length === 0) {
    return <Empty>Sem caminhos definidos</Empty>;
  }
  return (
    <>
      <div className="flex h-2 rounded-full overflow-hidden" style={{ background: "var(--surface-2)" }}>
        {paths.map((path, index) => (
          <div
            key={index}
            style={{
              width: `${total > 0 ? ((Number(path["weight"]) || 0) / total) * 100 : 100 / paths.length}%`,
              background: index % 2 === 0 ? "var(--flow-accent)" : "var(--border-hover)",
            }}
          />
        ))}
      </div>
      <Pills items={paths.map((path) => `${path["weight"] ?? 0}%`)} />
      {total !== 100 ? <Empty>Peso total {total}%</Empty> : null}
    </>
  );
}

const VERB_COPY: Record<string, string> = {
  add_tag: "Adicionar etiqueta",
  remove_tag: "Remover etiqueta",
  set_field: "Definir campo",
  clear_field: "Limpar campo",
  subscribe_sequence: "Inscrever",
  unsubscribe_sequence: "Cancelar inscrição",
  open_conversation: "Abrir conversa",
  close_conversation: "Encerrar conversa",
  assign_conversation: "Atribuir",
  notify_members: "Notificar",
};

function ActionPreview({ config }: PreviewProps) {
  const actions = list(isRecord(config) ? config["actions"] : undefined);
  if (actions.length === 0) {
    return <Empty>Sem ações definidas</Empty>;
  }
  return (
    <Pills
      items={actions.map((action) => {
        const verb = String(action["verb"] ?? "");
        const subject = action["tag"] ?? action["field"] ?? action["sequence"] ?? action["member"] ?? "";
        return `${VERB_COPY[verb] ?? verb}${subject ? ` ${subject}` : ""}`;
      })}
    />
  );
}

function SmartDelayPreview({ config }: PreviewProps) {
  if (!isRecord(config)) {
    return <Empty>Ainda não configurado</Empty>;
  }
  if (config["mode"] === "date" && isRecord(config["date"])) {
    const date = config["date"];
    return <p>Esperar até {String(date["field"] ?? date["datetime"] ?? "uma data")}</p>;
  }
  if (isRecord(config["duration"])) {
    const duration = config["duration"];
    return (
      <p>
        Esperar {String(duration["value"] ?? "?")} {ENUM_LABELS[String(duration["unit"] ?? "")] ?? String(duration["unit"] ?? "")}
      </p>
    );
  }
  return <Empty>Ainda não configurado</Empty>;
}

function DataCollectionPreview({ config }: PreviewProps) {
  if (!isRecord(config)) {
    return <Empty>Ainda não configurado</Empty>;
  }
  const target = isRecord(config["target"]) ? String(config["target"]["key"] ?? "") : "";
  return (
    <>
      <p>{truncate(String(config["question"] ?? ""))}</p>
      <Pills items={[ENUM_LABELS[String(config["reply_type"] ?? "text")] ?? variantLabel(String(config["reply_type"] ?? "text")), target].filter(Boolean)} />
    </>
  );
}

function ExternalRequestPreview({ config }: PreviewProps) {
  if (!isRecord(config)) {
    return <Empty>Ainda não configurado</Empty>;
  }
  const url = String(config["url"] ?? "");
  let shown = url;
  try {
    // A URL full of {{placeholders}} will not parse; the raw prefix is the
    // honest fallback rather than an empty card.
    shown = new URL(url).host;
  } catch {
    shown = truncate(url, 40);
  }
  return (
    <p>
      <span className="fb-pill">{String(config["method"] ?? "GET")}</span> {shown}
    </p>
  );
}

function StartFlowPreview({ config, picklists }: PreviewProps) {
  const id = isRecord(config) ? String(config["flow_id"] ?? "") : "";
  const target = picklists.flows.find((flow) => flow.id === id);
  if (!id) {
    return <Empty>Nenhum fluxo selecionado</Empty>;
  }
  return target ? <p>{target.label}</p> : <Empty>Fluxo desconhecido ({truncate(id, 20)})</Empty>;
}

function TextFieldPreview(key: string) {
  return function Preview({ config }: PreviewProps) {
    const value = isRecord(config) ? config[key] : undefined;
    return typeof value === "string" && value ? <p>{truncate(value)}</p> : <Empty>Vazio</Empty>;
  };
}

/**
 * What an unknown node type gets: up to three of its required scalar fields,
 * read straight off the schema. Not as good as a hand-written preview, but far
 * better than a blank card, and it costs the later layer nothing.
 */
export function DefaultPreview({ config, type }: PreviewProps & { type: string }) {
  const schema = deref(configSchema(type));
  if (!isRecord(config)) {
    return <Empty>Ainda não configurado</Empty>;
  }
  if (isTaggedUnion(schema)) {
    const tag = schema?.discriminator ? config[schema.discriminator.propertyName] : undefined;
    return tag ? <span className="fb-pill">{variantLabel(String(tag))}</span> : <Empty>Ainda não configurado</Empty>;
  }

  const scalar = (property: JsonSchema | undefined) => {
    const types = typesOf(deref(property));
    return types.some((candidate) => ["string", "number", "integer", "boolean"].includes(candidate));
  };

  const shown = (schema?.required ?? [])
    .filter((key) => scalar(schema?.properties?.[key]))
    .slice(0, 3)
    .map((key) => `${labelFor(key)}: ${String(config[key] ?? "")}`);

  return shown.length > 0 ? <Pills items={shown} /> : <Empty>Pronto</Empty>;
}

const PREVIEWS: Record<string, (props: PreviewProps) => ReactNode> = {
  send_message: SendMessagePreview,
  condition: ConditionPreview,
  randomizer: RandomizerPreview,
  action: ActionPreview,
  smart_delay: SmartDelayPreview,
  data_collection: DataCollectionPreview,
  external_request: ExternalRequestPreview,
  start_flow: StartFlowPreview,
  send_sms: TextFieldPreview("text"),
  send_email: TextFieldPreview("subject"),
  note: TextFieldPreview("text"),
};

export function NodePreview({ type, ...props }: PreviewProps & { type: string }) {
  const Preview = PREVIEWS[type];
  return Preview ? <>{Preview(props)}</> : <DefaultPreview {...props} type={type} />;
}
