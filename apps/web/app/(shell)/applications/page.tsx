"use client";
import dynamic from "next/dynamic";
import { applicationsPage } from "@/lib/abilities/page-code";
const ApplicationsPage = dynamic(applicationsPage, { ssr: false });
export default function Page() { return <ApplicationsPage />; }
