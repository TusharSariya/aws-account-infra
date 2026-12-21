create extension if not exists vector with schema extensions;
create schema if not exists chat;
revoke all on schema chat from public, anon, authenticated;
grant usage, create on schema chat to chat_runtime;
grant usage on schema extensions to chat_runtime;
alter role chat_runtime set search_path = chat, extensions;
