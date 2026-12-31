package com.consentcare.core.service;

import com.consentcare.core.dto.CareDtos.*;
import com.consentcare.core.dto.PageResponse;
import com.consentcare.core.model.*;
import com.consentcare.core.repository.*;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.springframework.data.domain.Page;
import org.springframework.data.domain.Pageable;
import org.springframework.security.access.AccessDeniedException;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

import java.time.LocalDate;
import java.time.OffsetDateTime;
import java.util.List;
import java.util.Set;

@Service
@RequiredArgsConstructor
@Slf4j
public class PrescriptionService {

    private static final Set<String> ALLOWED_ADMIN_STATUSES = Set.of("GIVEN", "HELD", "REFUSED", "MISSED", "DELAYED");

    private final PrescriptionRepository prescriptionRepository;
    private final PrescriptionItemRepository itemRepository;
    private final MedicationAdministrationRepository adminRepository;
    private final DoctorRepository doctorRepository;
    private final NurseRepository nurseRepository;
    private final PatientRepository patientRepository;
    private final EncounterRepository encounterRepository;
    private final DoctorNurseAssignmentRepository assignmentRepository;
    private final ConsentRepository consentRepository;
    private final NotificationService notificationService;
    private final AuditService auditService;

    @Transactional
    public PrescriptionResponse create(CreatePrescriptionRequest req, User doctorUser) {
        Doctor doctor = doctorRepository.findByUserId(doctorUser.getId())
                .orElseThrow(() -> new IllegalArgumentException("Only verified medical doctors can prescribe medication."));

        Patient patient = patientRepository.findById(req.patientId())
                .orElseThrow(() -> new IllegalArgumentException("Patient not found: " + req.patientId()));

        if (req.encounterId() != null) {
            Encounter encounter = encounterRepository.findById(req.encounterId())
                    .orElseThrow(() -> new IllegalArgumentException("Encounter not found: " + req.encounterId()));
            if (!encounter.getPatientId().equals(patient.getId())) {
                throw new IllegalArgumentException("Encounter #" + req.encounterId() + " does not belong to patient #" + patient.getId());
            }
        }

        Prescription prescription = Prescription.builder()
                .patientId(patient.getId())
                .doctorId(doctor.getId())
                .encounterId(req.encounterId())
                .status("ACTIVE")
                .notes(req.notes())
                .createdAt(OffsetDateTime.now())
                .build();
        prescription = prescriptionRepository.save(prescription);

        for (PrescriptionItemInput item : req.items()) {
            PrescriptionItem pi = PrescriptionItem.builder()
                    .prescriptionId(prescription.getId())
                    .medicationName(item.medicationName().trim())
                    .dosage(item.dosage().trim())
                    .frequency(item.frequency().trim())
                    .durationDays(item.durationDays() > 0 ? item.durationDays() : 7)
                    .instructions(item.instructions())
                    .startDate(LocalDate.now())
                    .endDate(LocalDate.now().plusDays(item.durationDays() > 0 ? item.durationDays() : 7))
                    .active(true)
                    .build();
            itemRepository.save(pi);
        }

        if (patient.getLinkedUserId() != null) {
            notificationService.createNotification(
                    patient.getLinkedUserId(),
                    "NEW_PRESCRIPTION",
                    "New Prescription Issued",
                    "Dr. " + doctorUser.getFullName() + " has issued a new prescription for your care.",
                    "Prescription",
                    prescription.getId().toString()
            );
        }

        auditService.logAction(doctorUser.getUsername(), Role.DOCTOR.name(), "CREATE_PRESCRIPTION", "Prescription", prescription.getId().toString(), "SUCCESS", "Prescription issued for patient " + patient.getId());

        return toResponse(prescription);
    }

    public List<PrescriptionResponse> listForPatient(Long patientId, User actor) {
        auditService.logAction(actor.getUsername(), actor.getRole().name(), "LIST_PRESCRIPTIONS", "Patient", patientId.toString(), "SUCCESS", "Listed patient prescriptions");
        return prescriptionRepository.findByPatientIdOrderByCreatedAtDesc(patientId).stream()
                .map(this::toResponse)
                .toList();
    }

    public PageResponse<PrescriptionResponse> listForPatientPaged(Long patientId, Pageable pageable, User actor) {
        auditService.logAction(actor.getUsername(), actor.getRole().name(), "LIST_PRESCRIPTIONS_PAGED", "Patient", patientId.toString(), "SUCCESS", "Listed paginated patient prescriptions");
        Page<Prescription> page = prescriptionRepository.findByPatientIdOrderByCreatedAtDesc(patientId, pageable);
        List<PrescriptionResponse> content = page.getContent().stream().map(this::toResponse).toList();
        return PageResponse.from(page, content);
    }

    @Transactional
    public void recordAdministration(RecordAdministrationRequest req, User actorUser) {
        PrescriptionItem item = itemRepository.findById(req.prescriptionItemId())
                .orElseThrow(() -> new IllegalArgumentException("Prescription item not found: " + req.prescriptionItemId()));

        Prescription prescription = prescriptionRepository.findById(item.getPrescriptionId())
                .orElseThrow(() -> new IllegalArgumentException("Prescription not found for item: " + item.getId()));

        if (!"ACTIVE".equalsIgnoreCase(prescription.getStatus()) || !item.isActive()) {
            throw new IllegalArgumentException("Cannot log administration for an inactive or discontinued prescription item.");
        }

        String normalizedStatus = (req.status() != null && !req.status().isBlank()) ? req.status().trim().toUpperCase() : "GIVEN";
        if (!ALLOWED_ADMIN_STATUSES.contains(normalizedStatus)) {
            throw new IllegalArgumentException("Invalid administration status. Allowed values: " + ALLOWED_ADMIN_STATUSES);
        }

        Long patientId = prescription.getPatientId();
        OffsetDateTime now = OffsetDateTime.now();
        Long nurseId = null;

        if (actorUser.getRole() == Role.NURSE) {
            Nurse nurse = nurseRepository.findByUserId(actorUser.getId())
                    .orElseThrow(() -> new AccessDeniedException("Only authorized nurses can log medication administration."));
            nurseId = nurse.getId();

            // Verify nurse belongs to an active care team under a doctor with active PRESCRIPTIONS/MEDICATIONS consent
            boolean isAuthorizedNurse = assignmentRepository.findByNurseIdAndActiveTrue(nurse.getId()).stream()
                    .anyMatch(assignment -> hasActivePrescriptionConsent(patientId, assignment.getDoctor().getId(), now));
            if (!isAuthorizedNurse) {
                auditService.logAction(actorUser.getUsername(), Role.NURSE.name(), "MEDICATION_ADMINISTERED", "MedicationAdministration", item.getId().toString(), "FAILURE", "Nurse not authorized on active care team for patient " + patientId);
                throw new AccessDeniedException("Nurse is not assigned to an active care team with prescription consent for patient #" + patientId);
            }
        } else if (actorUser.getRole() == Role.DOCTOR) {
            Doctor doctor = doctorRepository.findByUserId(actorUser.getId())
                    .orElseThrow(() -> new AccessDeniedException("Doctor profile not found"));
            boolean hasConsent = hasActivePrescriptionConsent(patientId, doctor.getId(), now);
            if (!hasConsent) {
                auditService.logAction(actorUser.getUsername(), Role.DOCTOR.name(), "MEDICATION_ADMINISTERED", "MedicationAdministration", item.getId().toString(), "FAILURE", "Doctor has no active consent for patient " + patientId);
                throw new AccessDeniedException("Doctor has no active prescription consent for patient #" + patientId);
            }
        } else {
            throw new AccessDeniedException("Only nurses or doctors can record medication administration.");
        }

        MedicationAdministration ma = MedicationAdministration.builder()
                .prescriptionItemId(item.getId())
                .nurseId(nurseId)
                .administeredAt(OffsetDateTime.now())
                .status(normalizedStatus)
                .notes(req.notes())
                .build();
        adminRepository.save(ma);

        auditService.logAction(actorUser.getUsername(), actorUser.getRole().name(), "MEDICATION_ADMINISTERED", "MedicationAdministration", ma.getId().toString(), "SUCCESS", "Medication " + item.getMedicationName() + " logged as " + ma.getStatus());
    }

    private boolean hasActivePrescriptionConsent(Long patientId, Long doctorId, OffsetDateTime now) {
        return consentRepository.findByPatientIdAndDoctorId(patientId, doctorId).stream()
                .anyMatch(c -> !c.isRevoked() && c.getStatus() != ConsentStatus.EXPIRED && c.getExpiresAt().isAfter(now) &&
                        (c.getCategory() == ConsentCategory.ENTIRE_RECORD ||
                         c.getCategory() == ConsentCategory.PRESCRIPTIONS ||
                         c.getCategory() == ConsentCategory.MEDICATIONS));
    }

    private PrescriptionResponse toResponse(Prescription p) {
        Doctor doctor = p.getDoctorId() != null ? doctorRepository.findById(p.getDoctorId()).orElse(null) : null;
        Patient patient = p.getPatientId() != null ? patientRepository.findById(p.getPatientId()).orElse(null) : null;

        List<PrescriptionItemResponse> items = itemRepository.findByPrescriptionId(p.getId()).stream()
                .map(i -> new PrescriptionItemResponse(
                        i.getId(),
                        i.getPrescriptionId(),
                        i.getMedicationName(),
                        i.getDosage(),
                        i.getFrequency(),
                        i.getDurationDays(),
                        i.getInstructions(),
                        i.getStartDate(),
                        i.getEndDate(),
                        i.isActive()
                ))
                .toList();

        return new PrescriptionResponse(
                p.getId(),
                p.getPatientId(),
                patient != null ? patient.getFullName() : "Patient #" + p.getPatientId(),
                p.getDoctorId(),
                doctor != null ? doctor.getUser().getFullName() : (p.getDoctorId() != null ? "Doctor #" + p.getDoctorId() : "Unassigned Doctor"),
                p.getEncounterId(),
                p.getStatus(),
                p.getNotes(),
                p.getCreatedAt(),
                items
        );
    }
}
